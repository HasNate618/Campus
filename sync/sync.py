"""Campus sync — deterministic Brightspace pull (H1 pilot).

Usage:  python -m sync  [--code CS 1100A] [--dry-run]

Pipeline per HANDOFF.md: enrollments → match pilot course → content
tree → download files → dropbox → news → syllabus → upsert SQLite →
pdf-extractor → AI digest → sync log + ntfy. All deterministic except
auth (manual, Duo). Deltas only — sha256 change detection.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import json
import logging
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

log = logging.getLogger(__name__)

import httpx

from sync.config import Config
from sync.d2l import D2LClient, D2LError, D2LAuthError
from sync.report import (  # re-exported: tests and callers import render_sync_log here
    SyncReport, build_report, render_sync_log,
)
from sync.db import DB
from sync.extractors import extract_to_text
from sync.token_store import TokenStore

try:
    from sync.convert import convert_office_to_pdf
except Exception:  # pragma: no cover — import guard only
    def convert_office_to_pdf(src: Path, timeout_s: int = 120) -> Path | None:
        return None

from agent.chat import llm_headers

TOPIC_TYPE_MAP = {1: "file", 2: "link", 3: "link"}


def _safe_name(s: str, max_len: int = 80) -> str:
    """Sanitize a filename for disk, PRESERVING the extension when truncating.

    Truncating the whole string chopped the suffix off long names: an 87-char
    "02- Section5 ... A Practice Guide.pdf" became an 80-char name ending
    mid-word with no extension at all, so the extractor could not tell what the
    file was and skipped real course content as "unsupported type". Shorten the
    stem and keep the suffix.
    """
    s = re.sub(r'[<>:"/\\|?*]', "_", s).strip().strip(".")
    if len(s) <= max_len:
        return s or "untitled"
    stem, dot, ext = s.rpartition(".")
    # Only a short trailing token is an extension; "Chapter 1. Introduction" has
    # a dot but no suffix, and there the plain truncation is right.
    if dot and 0 < len(ext) <= 10:
        keep = max_len - len(ext) - 1
        if keep > 0:
            return stem[:keep] + "." + ext
    return s[:max_len] or "untitled"


def _media_bs_id(name: str) -> int:
    """Synthetic stable Brightspace id for module-media topic nodes (files
    materialized from description links). Hash-derived so re-syncs upsert
    instead of duplicating; can't collide with real content-tool ids."""
    return int(hashlib.sha1(name.encode()).hexdigest()[:8], 16)


def rewrite_dropbox_quicklinks(db, course_id: int) -> int:
    """Module descriptions link their 'submit here' dropbox folders as D2L
    quickLink dialogs (/d2l/common/dialogs/quickLink/quickLink.d2l?...type=
    dropbox). The SPA router can't route /d2l/... — clicking those anchors
    fell through to the catch-all route (home screen). Rewrite each anchor
    href to the LOCAL assignment page (/courses/<id>/assignments/<aid>),
    matching anchor text against assignment titles (they're identical in
    the source HTML). Idempotent: once rewritten, the pattern no longer
    matches. Returns the number of rewritten anchors."""
    assignments = {}
    for aid, t in db.conn.execute(
            "SELECT id, title FROM assignments WHERE course_id=?", (course_id,)):
        assignments[re.sub(r"\s+", " ", t.strip().casefold())] = aid
    if not assignments:
        return 0
    pat = re.compile(
        r'(<a[^>]*?)\s+href="([^"]*quickLink\.d2l\?[^"]*type=dropbox[^"]*)"([^>]*)>'
        r'(.*?)</a>', re.S | re.I)
    n = 0
    for row in db.conn.execute(
            "SELECT id, description FROM content_nodes "
            "WHERE course_id=? AND description IS NOT NULL", (course_id,)):
        desc = row["description"]

        def _fix(m):
            nonlocal n
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(4))).strip().casefold()
            aid = assignments.get(text)
            if aid is None:
                for t, a in assignments.items():  # anchor may be a truncated prefix
                    if len(text) >= 8 and t.startswith(text):
                        aid = a
                        break
            target = (f"/courses/{course_id}/assignments/{aid}" if aid
                      else f"/courses/{course_id}/assignments")
            n += 1
            return f'{m.group(1)} href="{target}"{m.group(3)}>{m.group(4)}</a>'

        new = pat.sub(_fix, desc)
        if new != desc:
            db.conn.execute(
                "UPDATE content_nodes SET description=? WHERE id=?", (new, row["id"]))
    db.conn.commit()
    return n


def _norm_code(code: str) -> str:
    return re.sub(r"\s+", "", code or "").upper()


def _extract_code(name: str) -> str:
    """'CS 1100A 001 LEC FW25: SOFTWARE CONSTRUCTION' -> 'CS1100A'."""
    head = (name or "").split(":")[0]
    m = re.match(r"([A-Z]+\s*\d{4}[A-Z]?)", head)
    return _norm_code(m.group(1)) if m else ""


def dropbox_submit_url(base_url: str, org_unit: int, folder_id: int) -> str:
    """Working submission-page URL for a dropbox folder. The folder-listing
    URL (`.../folders/{id}/`) errors in Brightspace; the submit-files page
    with db + ou does not."""
    return (f"{base_url}/d2l/lms/dropbox/user/folder_submit_files.d2l"
            f"?db={folder_id}&grpid=0&isprv=0&bp=0&ou={org_unit}")


_PDF_MAGIC = b"%PDF-"


def looks_like_pdf(path: Path) -> bool:
    """Is this a PDF by CONTENT rather than by name?

    Brightspace occasionally serves a file with its extension stripped — a 153 KB
    course PDF arrived as "...A Practice Gu" with no suffix — so a suffix is not
    evidence of the type. Five bytes settle it: every PDF starts with %PDF-.
    """
    try:
        with open(path, "rb") as f:
            return f.read(len(_PDF_MAGIC)) == _PDF_MAGIC
    except OSError:
        return False


class SyncEngine:
    def __init__(self, cfg: Config, db: DB, client: D2LClient, model: str | None = None):
        self.cfg = cfg
        self.db = db
        self.client = client
        self.model = model or cfg.llm_model  # --model flag overrides config
        self.stats = {"courses_processed": 0, "files_new": 0,
                      "files_changed": 0, "announcements_new": 0,
                      "facts_added": 0, "pdfs_extracted": 0,
                      "grade_values_changed": 0}
        self.deltas: list[dict] = []  # for the AI digest
        # Hard extraction failures for this run. Deliberate skips (oversize,
        # long scan, unsupported type) are not failures and stay out.
        self.extraction_failures: list[str] = []
        # Modules whose child fetch failed (see the content walk). Kept apart
        # from extraction failures: this is "we may be missing a whole branch
        # of the course", not "one file would not convert".
        self.content_failures: list[str] = []
        self._last_miner_raw: str | None = None  # raw miner output for audit provenance
        # Courses whose fact mining failed this run. Mining is best-effort, but a
        # failure is NOT retried by a later sync: the delta gate keys on this
        # run's deltas plus undigested announcements, and news is stamped
        # digested_at when fetched — so whatever this run failed to mine is
        # effectively lost. Surfaced via sync_runs.error, never swallowed.
        self.mining_failures: list[str] = []
        # Courses whose LMS sync raised this run. One transient error used to
        # propagate to the outer handler, mark the WHOLE run failed and skip
        # every remaining course (discarding their extraction and mining too).
        # Recorded per course so the run can finish 'partial' instead.
        self.course_failures: list[tuple[str, str]] = []

    # ── enrollments ─────────────────────────────────────────────────────
    def fetch_enrollments(self, active_only: bool = False) -> list[dict]:
        items: list[dict] = []
        bookmark = None
        while True:
            # no isActive filter: pilot course (CS 1100A) is a past enrollment
            path = self.client.lp("/enrollments/myenrollments/?orgUnitTypeId=3")
            if active_only:
                path = path.replace("?", "?isActive=true&", 1)
            if bookmark:
                path += f"&bookmark={bookmark}"
            data = self.client.get(path)
            items.extend(data.get("Items", []))
            paging = data.get("PagingInfo") or {}
            if paging.get("HasMoreItems") and paging.get("Bookmark"):
                bookmark = paging["Bookmark"]
            else:
                break
        return items

    def match_course(self, enrollments: list[dict], code: str) -> dict | None:
        target = _norm_code(code)
        for e in enrollments:
            ou = e.get("OrgUnit", {})
            candidates = {_norm_code(ou.get("Code", ""))}
            # LMS enrollments use UGRD_xxxx codes; the human course
            # code ("CS 1100A") only appears in the Name field
            name_code = _extract_code(ou.get("Name", ""))
            if name_code:
                candidates.add(name_code)
            if target in candidates:
                return ou
        return None

    # ── content tree ────────────────────────────────────────────────────
    def sync_content(self, course_id: int, org_unit: int, course_dir: Path) -> None:
        _root = self.client.get(self.client.le(org_unit, "/content/root/"))
        # The root endpoint returns a JSON array of modules. Coerce rather than
        # trust it: a non-list payload (an error object, say) must iterate as
        # nothing instead of as dict keys.
        root: list = _root if isinstance(_root, list) else []
        content_dir = course_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        # Freshness: every node carries the LMS's LastModifiedDate and the time
        # we last saw it in the tree. A clean walk also tells us what vanished.
        now = datetime.datetime.now().isoformat(timespec="seconds")
        failures_before = len(self.content_failures)
        seen: set[int] = set()

        def walk(modules: list, parent_bs_id: int | None, path_parts: list[str],
                 sort_base: int = 0) -> None:
            for idx, item in enumerate(modules):
                bs_id = item.get("Id")
                if bs_id is not None:
                    seen.add(bs_id)
                # Brightspace sends Description as {Text, Html} — prefer the
                # HTML: module landing pages (course schedule tables, banner
                # images, embedded hyperlinks like the Git/Unity tutorial)
                # only survive in the Html form; .Text flattens them.
                desc_obj = item.get("Description") or {}
                description = desc_obj.get("Html") or desc_obj.get("Text") or None
                lms_modified = item.get("LastModifiedDate")
                node = {
                    "brightspace_id": bs_id,
                    "parent_brightspace_id": parent_bs_id,
                    "title": item.get("Title", "untitled"),
                    "description": description,
                    "is_hidden": item.get("IsHidden", False),
                    "is_locked": item.get("IsLocked", False),
                    "sort_order": sort_base + idx,
                    "lms_seen_at": now,
                }
                if item.get("Type") == 0:  # module
                    node["node_type"] = "module"
                    node["due_at"] = item.get("ModuleDueDate")
                    node["lms_modified_at"] = lms_modified
                    self.db.upsert_content_node(course_id, node)
                    children: list = []
                    try:
                        _children = self.client.get(
                            self.client.le(org_unit, f"/content/modules/{bs_id}/structure/"))
                        children = _children if isinstance(_children, list) else []
                    except Exception as exc:
                        # Do NOT swallow this. A failed structure fetch leaves the
                        # module looking empty, and an empty module is
                        # indistinguishable from one the instructor never filled
                        # in — so content would go missing with no trace. ECE
                        # 4436A's "Labs & Assignments" module is empty in the
                        # mirror; if the fetch is what failed, this is how we find
                        # out.
                        self.content_failures.append(
                            f"course {course_id}: module {bs_id} "
                            f"({str(item.get('Title') or '')[:40]}) structures "
                            f"{type(exc).__name__}: {str(exc)[:120]}")
                        log.warning("content module %s structure failed: %s", bs_id, exc)
                    walk(children, bs_id, path_parts + [_safe_name(item.get("Title", ""))], 0)
                else:  # topic
                    ttype = item.get("TopicType", 0)
                    node["node_type"] = "topic"
                    node["topic_type"] = TOPIC_TYPE_MAP.get(ttype, "other")
                    node["due_at"] = item.get("DueDate") or item.get("EndDate")
                    if ttype in (2, 3):
                        node["url"] = item.get("Url")
                    if ttype == 1:  # file topic — refresh only when the LMS says it changed
                        prev = self.db.content_node_state(course_id, bs_id)
                        # lms_modified_at is stamped by _download_topic_file only
                        # once the file is confirmed current, so a failed fetch
                        # retries on the next run instead of looking fresh.
                        node_id = self.db.upsert_content_node(course_id, node)
                        force = (prev is None or prev["lms_modified_at"] != lms_modified
                                 or lms_modified is None)
                        self._download_topic_file(course_id, org_unit, bs_id,
                                                  item.get("Title", ""), content_dir,
                                                  path_parts, force=force,
                                                  lms_modified_at=lms_modified,
                                                  node_id=node_id)
                    else:
                        node["lms_modified_at"] = lms_modified
                        self.db.upsert_content_node(course_id, node)

        walk(root, None, [])
        # Missing-in-LMS marking only after a COMPLETE walk: one failed module
        # structure fetch means we do not know what is under that module, and
        # flagging its children missing would be a lie.
        if len(self.content_failures) == failures_before:
            self.db.mark_missing_content_nodes(course_id, seen, now)
            self.db.refresh_file_missing_flags(course_id, now)

    def _download_topic_file(self, course_id: int, org_unit: int, topic_id: int,
                             title: str, content_dir: Path, path_parts: list[str],
                             force: bool = True,
                             lms_modified_at: str | None = None,
                             node_id: int | None = None) -> bool:
        # fast path: topic already has a linked file on disk and the LMS says it
        # has not changed — skip the download. `force` comes from the content
        # walk's LastModifiedDate comparison (or a null timestamp fallback).
        linked = self.db.conn.execute(
            """SELECT f.id FROM files f
               JOIN content_nodes cn ON cn.id = f.content_node_id
               WHERE cn.course_id=? AND cn.brightspace_id=?""",
            (course_id, topic_id)).fetchone()
        if linked:
            p = Path(self.cfg.data_root) / self.db.conn.execute(
                "SELECT path FROM files WHERE id=?", (linked["id"],)).fetchone()["path"]
            if p.exists() and not force:
                return True
        try:
            resp = self.client.get_raw(self.client.le(org_unit, f"/content/topics/{topic_id}/file"))
        except D2LError:
            return False
        body = resp.content
        if len(body) > self.cfg.max_file_size:
            return False
        # filename from Content-Disposition, else topic title (unquote %20 etc)
        disp = resp.headers.get("content-disposition", "")
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disp)
        raw_name = m.group(1) if m else title
        filename = _safe_name(urllib.parse.unquote(raw_name))
        subdir = content_dir.joinpath(*path_parts) if path_parts else content_dir
        subdir.mkdir(parents=True, exist_ok=True)
        rel = str((subdir / filename).relative_to(self.cfg.data_root))
        sha = hashlib.sha256(body).hexdigest()
        # link the file to its content topic (topic_id == the content node's
        # brightspace id, upserted earlier in the walk) so the UI can show
        # what file a topic has
        if node_id is None:
            node = self.db.conn.execute(
                "SELECT id FROM content_nodes WHERE course_id=? AND brightspace_id=?",
                (course_id, topic_id)).fetchone()
            node_id = node["id"] if node else None
        file_id, is_new, changed = self.db.upsert_file(
            course_id, rel, "slide" if filename.lower().endswith((".pdf", ".ppt", ".pptx")) else "other",
            "brightspace", sha, len(body), node_id)
        wrote = False
        dest = subdir / filename
        if is_new:
            dest.write_bytes(body)
            wrote = True
            self.stats["files_new"] += 1
            self.deltas.append({"kind": "file_new", "path": rel,
                                "course_id": course_id, "title": filename,
                                "file_id": file_id,
                                "node_id": node_id})
        elif changed:
            dest.write_bytes(body)
            wrote = True
            self.stats["files_changed"] += 1
            self.deltas.append({"kind": "file_changed", "path": rel,
                                "course_id": course_id, "title": filename,
                                "file_id": file_id,
                                "node_id": node_id})
        elif not dest.exists():
            # Local copy vanished (deleted from disk) though the LMS bytes are
            # unchanged: put it back without recording a content change.
            dest.write_bytes(body)
            wrote = True
        if wrote:
            self._maybe_convert_office(dest)
        # The file is confirmed current for this LMS timestamp (new, rewritten,
        # or identical bytes); only now is it safe to remember the timestamp.
        self.db.mark_content_node_fetched(course_id, topic_id, lms_modified_at)
        return True

    # ── embedded resources (PDFs linked inside content HTML) ─────────────
    EMBEDDED_EXTS = (".pdf", ".ppt", ".pptx", ".doc", ".docx", ".xlsx", ".xls", ".zip")

    def _head_validators(self, url: str, headers: dict) -> dict | None:
        """HEAD an enforced content URL and return its change validators.

        Returns None when the response cannot be trusted as a freshness check
        (network error, non-200, HTML login interstitial, or no ETag /
        Last-Modified / Content-Length). Callers then fall back to downloading
        the body and sha-comparing."""
        try:
            r = httpx.head(url, headers=headers, follow_redirects=True, timeout=30)
        except Exception:
            return None
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("content-type") or "").lower()
        if "html" in ctype:
            return None
        etag = r.headers.get("etag")
        last_modified = r.headers.get("last-modified")
        cl = r.headers.get("content-length")
        size = int(cl) if cl and cl.isdigit() else None
        if not etag and not (last_modified and size is not None):
            return None
        return {"etag": etag, "last_modified": last_modified, "size": size}

    def _remote_unchanged(self, rel: str, validators: dict | None) -> bool:
        """True when the stored lms_files record matches these HTTP
        validators: the bytes at `rel` need no re-download. A weak match (only
        ETag present) is trusted; missing validators always mean 'not known to
        be unchanged'."""
        if not validators:
            return False
        st = self.db.lms_file_state_full(rel)
        if st is None:
            return False
        if validators.get("etag") and st["etag"] == validators["etag"]:
            return True
        if (validators.get("last_modified") and st["last_modified"]
                and validators["last_modified"] == st["last_modified"]
                and validators.get("size") is not None
                and validators["size"] == st["size"]):
            return True
        return False

    def _reconcile_node_embedded(self, node_id: int, html_rel: str,
                                 referenced: set[str], now: str) -> None:
        """A freshly fetched page is the authoritative list of what its topic
        links. Previously registered embedded files the page no longer links
        are flagged missing (kept on disk), and referenced ones cleared."""
        rows = self.db.conn.execute(
            "SELECT path FROM files WHERE content_node_id=?", (node_id,)).fetchall()
        for r in rows:
            p = r["path"]
            if p == html_rel or not p.lower().endswith(self.EMBEDDED_EXTS):
                continue
            self.db.set_file_missing_by_path(p, p not in referenced, now)

    def sync_embedded(self, course_id: int, org_unit: int, course_dir: Path) -> None:
        """Fetch course-content binaries linked inside downloaded HTML
        (Brightspace Elements Pages link the real deck statically, e.g.
        /content/enforced/{orgUnit}/Lectures/Version-Control-and-Git.pdf).
        Saves under content/, registers as a file on the owning topic node
        (so the dashboard gets a PDF entry), queues extraction, and rewrites
        the link to /api/assets so it opens locally instead of the raw URL.

        Freshness: the page itself is only re-downloaded when its topic's
        LastModifiedDate changes (sync_content); each enforced file is HEADed
        and only fetched when its ETag / Last-Modified + size differs from the
        last recorded values."""
        content_dir = course_dir / "content"
        if not content_dir.exists():
            return
        try:
            from tools.cache_images import _session_headers
            headers = _session_headers(self.cfg)
        except Exception:
            return
        asset_base = f"/api/assets/{course_dir.relative_to(self.cfg.data_root)}"
        now = datetime.datetime.now().isoformat(timespec="seconds")
        for html in sorted(content_dir.rglob("*.html")):
            try:
                raw = html.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            html_rel = str(html.relative_to(self.cfg.data_root))
            node = self.db.conn.execute(
                """SELECT f.content_node_id FROM files f WHERE f.path=?""",
                (html_rel,)).fetchone()
            node_id = node["content_node_id"] if node else None
            rewritten = raw
            referenced: set[str] = set()
            saw_enforced = False
            for url in re.findall(r'href="(https?://[^"]+)"', raw):
                # enforced URLs carry the enrollment suffix: /content/enforced/{org_unit}-{ENROLLMENT}/{path}
                m = re.match(rf"https?://[^/]+/content/enforced/{org_unit}[-A-Za-z0-9_]*/([^\"?#]+)", url)
                if not m:
                    continue
                path_part = urllib.parse.unquote(m.group(1))
                if not path_part.lower().endswith(self.EMBEDDED_EXTS):
                    continue
                saw_enforced = True
                filename = _safe_name(path_part.split("/")[-1])
                dest_dir = content_dir.joinpath(*path_part.split("/")[:-1])
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / filename
                rel = str(dest.relative_to(self.cfg.data_root))
                referenced.add(rel)
                asset_url = f"{asset_base}/{urllib.parse.quote(path_part)}"
                validators = self._head_validators(url, headers)
                if (dest.exists() and dest.stat().st_size > 0
                        and self._remote_unchanged(rel, validators)):
                    # the LMS says the bytes are current — skip the body GET
                    if node_id is not None:
                        rewritten = rewritten.replace(url, asset_url, 1)
                    continue
                try:
                    resp = httpx.get(url, headers=headers, follow_redirects=True, timeout=120)
                    resp.raise_for_status()
                except Exception:
                    continue
                # guard: a 200 with text/html is the D2L login/interstitial
                # page (stale session cookies) — never save HTML as a binary
                ctype = (resp.headers.get("content-type") or "").lower()
                if "html" in ctype:
                    continue
                body = resp.content
                if len(body) > self.cfg.max_file_size or not body:
                    continue
                sha = hashlib.sha256(body).hexdigest()
                kind = "slide" if filename.lower().endswith((".pdf", ".ppt", ".pptx")) else "other"
                file_id, is_new, changed = self.db.upsert_file(
                    course_id, rel, kind, "brightspace", sha, len(body), node_id)
                wrote = False
                if is_new:
                    dest.write_bytes(body)
                    wrote = True
                    self.stats["files_new"] += 1
                    self.deltas.append({"kind": "file_new", "path": rel,
                                        "course_id": course_id, "title": filename,
                                        "file_id": file_id, "node_id": node_id})
                elif changed:
                    dest.write_bytes(body)
                    wrote = True
                    self.stats["files_changed"] += 1
                    self.deltas.append({"kind": "file_changed", "path": rel,
                                        "course_id": course_id, "title": filename,
                                        "file_id": file_id, "node_id": node_id})
                elif not dest.exists():
                    # same bytes, local copy vanished: restore it silently
                    dest.write_bytes(body)
                    wrote = True
                if wrote:
                    self._maybe_convert_office(dest)
                self.db.record_lms_file(
                    rel, None, len(body), sha,
                    etag=(validators or {}).get("etag") or resp.headers.get("etag"),
                    last_modified=(validators or {}).get("last_modified")
                    or resp.headers.get("last-modified"))
                if node_id is not None:
                    rewritten = rewritten.replace(url, asset_url, 1)
            if rewritten != raw:
                html.write_text(rewritten, encoding="utf-8")
                data = rewritten.encode("utf-8")
                # The bytes on disk are the rewritten page, not the LMS bytes:
                # keep the row matching disk so the next check is not a phantom
                # change. Not a content change — no delta, processed untouched.
                self.db.update_file_meta(html_rel, hashlib.sha256(data).hexdigest(),
                                         len(data))
            if saw_enforced and node_id is not None:
                self._reconcile_node_embedded(node_id, html_rel, referenced, now)

    # ── module-description media (files/videos linked inside module HTML) ─
    # Some courses (SE 2203B) never attach files to content topics — the real
    # material is linked from module descriptions as /content/enforced/...
    # URLs and quickLink coursefile dialogs. The content walk + sync_embedded
    # (which scans on-disk *.html only) never see those, so the files were
    # neither downloaded nor registered. This pass materializes them:
    # download → save under content/Units/ → create a topic under the module →
    # register the file (extractable, indexable, chips in the tree) → rewrite
    # the stored description link to the local /api/assets URL. Idempotent:
    # one file per canonical filename (dedup across modules AND URL forms),
    # synthetic topic ids are hash-stable.
    MODULE_MEDIA_EXTS = (".pdf", ".ppt", ".pptx", ".doc", ".docx",
                         ".xlsx", ".xls", ".zip", ".mp4", ".webm", ".mov")

    def _fetch_media(self, url: str, headers: dict) -> bytes | None:
        """Session-cookie fetch of a Brightspace enforced URL; None on any
        failure or if the response is an HTML interstitial (login page)."""
        try:
            r = httpx.get(url, headers=headers, follow_redirects=False, timeout=120)
            if r.status_code != 200 or not r.content:
                print(f"  [module-media] fetch {r.status_code}: {url}")
                return None
            if b"<!DOCTYPE" in r.content[:200]:
                print(f"  [module-media] fetch returned HTML (auth redirect?): {url}")
                return None
            if len(r.content) > self.cfg.max_file_size:
                print(f"  [module-media] fetch too large ({len(r.content)} bytes): {url}")
                return None
            ctype = (r.headers.get("content-type") or "").lower()
            if "html" in ctype:
                print(f"  [module-media] fetch content-type={ctype}: {url}")
                return None
            return r.content
        except Exception as e:
            print(f"  [module-media] fetch error: {url}: {e}")
            return None

    def sync_module_media(self, course_id: int, org_unit: int, course_dir: Path) -> None:
        course = self.db.conn.execute(
            "SELECT term, code FROM courses WHERE id=?", (course_id,)).fetchone()
        if not course:
            return
        try:
            from tools.cache_images import _session_headers
            headers = _session_headers(self.cfg)
        except Exception as e:
            print(f"  [module-media] failed to get session headers: {e}")
            return
        code_dir = course["code"].replace(" ", "")
        enroll_suffix: str | None = None
        self._cf_suffix_cache: dict[int, str | None] = {}

        def canon_key(name: str) -> str:
            return re.sub(r"[^a-z0-9.]", "", name.lower())

        def _cf_suffix(org_unit: int, fid: str) -> str | None:
            """MATH 2151A-style courses use coursefile quickLinks whose
            fileId is a FILENAME and have no /content/enforced/ URLs in any
            description to derive the enforced suffix from. The quickLink
            dialog redirects to /content/enforced/<suffix>/<fileId> — one
            redirect reveals the suffix, which serves every file in the
            course. Cached per org unit."""
            if org_unit in self._cf_suffix_cache:
                return self._cf_suffix_cache[org_unit]
            suffix: str | None = None
            try:
                url = (f"{self.cfg.base_url}/d2l/common/dialogs/quickLink/"
                       f"quickLink.d2l?ou={org_unit}&type=coursefile&fileId="
                       f"{urllib.parse.quote(fid)}")
                resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                              timeout=30)
                m = re.search(r"/content/enforced/(\d+-[A-Za-z0-9_]+)/", resp.geturl())
                suffix = m.group(1) if m else None
            except Exception as e:
                print(f"  [module-media] quickLink resolve failed for {fid} (ou={org_unit}): {e}")
                suffix = None
            self._cf_suffix_cache[org_unit] = suffix
            return suffix

        # pass 1: collect targets (one per canonical filename) + per-module refs
        now = datetime.datetime.now().isoformat(timespec="seconds")
        targets: list[dict] = []
        by_key: dict[str, dict] = {}
        module_refs: list[tuple[int, str, dict]] = []  # (node row id, raw url, target)
        module_rows: dict[int, object] = {}
        refs_by_module: dict[int, list[dict]] = {}
        for row in self.db.conn.execute(
                "SELECT id, brightspace_id, description, lms_modified_at, "
                "media_lms_modified_at FROM content_nodes "
                "WHERE course_id=? AND node_type='module' AND description IS NOT NULL",
                (course_id,)).fetchall():
            desc = row["description"]
            module_rows[row["id"]] = row
            # Only re-check a module's media when the LMS says the module changed
            # (or it was never checked / has no timestamp).
            mod_changed = (row["lms_modified_at"] is None
                           or row["media_lms_modified_at"] != row["lms_modified_at"])
            if enroll_suffix is None:
                m = re.search(r"/content/enforced/(\d+-[A-Za-z0-9_]+)/", desc)
                if m:
                    enroll_suffix = m.group(1)
            for raw in re.findall(r'(?:href|src)="([^"]+)"', desc):
                if (raw.startswith("/api/assets") or raw.startswith("#")
                        or "youtube.com" in raw or "vimeo" in raw):
                    continue
                path_part = None
                m = re.match(
                    r"^(?:https?://[^/]+)?(/content/enforced/\d+-[A-Za-z0-9_]+/[^\"?#]+)", raw)
                if m:
                    # unquote %20 etc AND HTML entities (&amp;) — enforced hrefs
                    # often carry the latter inside module HTML
                    path_part = html.unescape(urllib.parse.unquote(m.group(1)))
                else:
                    q = re.search(
                        r"quickLink\.d2l\?[^\"']*type=coursefile[^\"']*fileId=([^&\"]+)", raw)
                    if q:
                        fid = urllib.parse.unquote(q.group(1)).replace("+", " ")
                        suffix = enroll_suffix or _cf_suffix(org_unit, fid)
                        if suffix:
                            path_part = f"/content/enforced/{suffix}/{fid}"
                if not path_part:
                    continue
                name = path_part.split("/")[-1]
                if not name.lower().endswith(self.MODULE_MEDIA_EXTS):
                    continue
                key = canon_key(name)
                tgt = by_key.get(key)
                if tgt is None:
                    tgt = {
                        "name": name,
                        "fetch_url": self.cfg.base_url + path_part,
                        "is_video": name.lower().endswith((".mp4", ".webm", ".mov")),
                        "module_bs_id": row["brightspace_id"],
                        "force": False,
                        "module_ids": [],
                    }
                    by_key[key] = tgt
                    targets.append(tgt)
                if mod_changed:
                    tgt["force"] = True
                if row["id"] not in tgt["module_ids"]:
                    tgt["module_ids"].append(row["id"])
                refs_by_module.setdefault(row["id"], []).append(tgt)
                module_refs.append((row["id"], raw, tgt))

        def reconcile_modules(keep_paths: set[str], failed: set[int]) -> None:
            """Stamp each changed module's check and flag its media the module
            no longer links as missing (kept on disk)."""
            for row_id, mrow in module_rows.items():
                mod_changed = (mrow["lms_modified_at"] is None
                               or mrow["media_lms_modified_at"] != mrow["lms_modified_at"])
                if not mod_changed:
                    continue
                if row_id not in failed:
                    self.db.mark_content_node_media_synced(row_id, mrow["lms_modified_at"])
                existing = self.db.conn.execute(
                    """SELECT DISTINCT f.path FROM files f
                       JOIN content_nodes cn ON cn.id = f.content_node_id
                       WHERE cn.parent_id=? AND f.path LIKE ?""",
                    (row_id, f"{course['term']}/{code_dir}/content/Units/%")).fetchall()
                for r in existing:
                    self.db.set_file_missing_by_path(r["path"], r["path"] not in keep_paths, now)

        if not targets:
            # a module may have dropped its last link: still reconcile.
            reconcile_modules(set(), set())
            return

        # pass 2: download + register. Every referencing module gets its OWN
        # topic row (the same file shows under each Readings module); the FILE
        # row stays unique — primary link via content_node_id (first topic),
        # the rest via file_topics — so extraction/search run exactly once.
        media_dir = course_dir / "content" / "Units"
        media_dir.mkdir(parents=True, exist_ok=True)
        asset_base = f"/api/assets/{course['term']}/{code_dir}/content/Units"
        rewrites: dict[int, list[tuple[str, str]]] = {}  # node row id -> [(raw, asset)]
        failed_module_ids: set[int] = set()
        for tgt in targets:
            fname = _safe_name(tgt["name"])
            dest = media_dir / fname
            rel = f"{course['term']}/{code_dir}/content/Units/{fname}"
            tgt["rel"] = rel
            exists = dest.exists() and dest.stat().st_size > 0
            body: bytes | None = None
            validators: dict | None = None
            if exists and not tgt["force"]:
                # module unchanged and local file present: nothing to ask the LMS
                body = dest.read_bytes()
            elif exists:
                validators = self._head_validators(tgt["fetch_url"], headers)
                if self._remote_unchanged(rel, validators):
                    body = dest.read_bytes()
            if body is None:
                body = self._fetch_media(tgt["fetch_url"], headers)
                if body is None:
                    print(f"  media fetch failed: {tgt['fetch_url']}")
                    failed_module_ids.update(tgt["module_ids"])
                    continue
                dest.write_bytes(body)
                self._maybe_convert_office(dest)
                self.db.record_lms_file(
                    rel, None, len(body), hashlib.sha256(body).hexdigest(),
                    etag=(validators or {}).get("etag"),
                    last_modified=(validators or {}).get("last_modified"))
            # videos stay EMBEDDED in the module HTML (the <video> element) —
            # cache + rewrite the src to the local asset, but never
            # materialize a tree row: the module page plays it inline.
            if tgt["is_video"]:
                asset = f"{asset_base}/{fname}"
                for row_id, raw, t in module_refs:
                    if t is tgt:
                        rewrites.setdefault(row_id, []).append((raw, asset))
                continue
            sha = hashlib.sha256(body).hexdigest()
            kind = "slide" if fname.lower().endswith((".pdf", ".ppt", ".pptx")) else "other"
            refs: dict[int, list[str]] = {}
            for row_id, raw, t in module_refs:
                if t is tgt:
                    refs.setdefault(row_id, []).append(raw)
            topics: list[int] = []
            for idx, row_id in enumerate(refs):
                mod = self.db.conn.execute(
                    "SELECT brightspace_id FROM content_nodes WHERE id=?",
                    (row_id,)).fetchone()
                if not mod:
                    continue
                tbs = _media_bs_id(f"{mod['brightspace_id']}:{tgt['name']}")
                node = self.db.conn.execute(
                    "SELECT id FROM content_nodes WHERE course_id=? AND brightspace_id=?",
                    (course_id, tbs)).fetchone()
                if node is None:
                    self.db.upsert_content_node(course_id, {
                        "brightspace_id": tbs,
                        "parent_brightspace_id": mod["brightspace_id"],
                        "node_type": "topic", "topic_type": "file",
                        "title": fname, "description": None,
                        "url": tgt["fetch_url"], "due_at": None,
                        "is_hidden": False, "is_locked": False,
                        "sort_order": 1000 + len(targets) + idx,
                    })
                    node = self.db.conn.execute(
                        "SELECT id FROM content_nodes WHERE course_id=? AND brightspace_id=?",
                        (course_id, tbs)).fetchone()
                topics.append(node["id"])
            if not topics:
                continue
            file_id, is_new, changed = self.db.upsert_file(
                course_id, rel, kind, "brightspace", sha, len(body), topics[0])
            for tid in topics:
                self.db.link_file_topic(file_id, tid)
            if is_new:
                self.stats["files_new"] += 1
                self.deltas.append({"kind": "file_new", "path": rel,
                                    "course_id": course_id, "title": fname,
                                    "file_id": file_id,
                                    "node_id": topics[0] if topics else None})
            elif changed:
                self.stats["files_changed"] += 1
                self.deltas.append({"kind": "file_changed", "path": rel,
                                    "course_id": course_id, "title": fname,
                                    "file_id": file_id,
                                    "node_id": topics[0] if topics else None})
            asset = f"{asset_base}/{fname}"
            for row_id, raws in refs.items():
                for raw in raws:
                    rewrites.setdefault(row_id, []).append((raw, asset))

        # Per-module reconciliation: stamp the module timestamp we just checked,
        # and flag files this module no longer links when its description changed.
        keep_all = {t["rel"] for t in targets if t.get("rel")}
        reconcile_modules(keep_all, failed_module_ids)

        # pass 3: rewrite stored descriptions to the local asset URLs
        for row_id, pairs in rewrites.items():
            row = self.db.conn.execute(
                "SELECT description FROM content_nodes WHERE id=?", (row_id,)).fetchone()
            desc = row["description"]
            for raw, asset in pairs:
                desc = desc.replace(f'"{raw}"', f'"{asset}"')
            self.db.conn.execute(
                "UPDATE content_nodes SET description=? WHERE id=?", (desc, row_id))
        self.db.conn.commit()
        print(f"  module media: {len(targets)} file(s) materialized, "
              f"{len(rewrites)} module description(s) rewritten")
        n = rewrite_dropbox_quicklinks(self.db, course_id)
        if n:
            print(f"  dropbox quickLinks → local assignment pages: {n}")

    # ── dropbox (assignments) ───────────────────────────────────────────
    def _fetch_linked_file(self, href: str) -> bytes | None:
        """Bytes for a D2L coursefile quickLink, or None.

        The href is the dropbox dialog URL, which 302s to
        `/content/enforced/<ou>-<offering>/<path>`; that root needs the BROWSER
        session, not the API bearer token, so the cookies saved at auth time are
        replayed. External links (a documentation site, say) are left alone.
        """
        import httpx
        import urllib.parse as _up

        host = (_up.urlparse(href).hostname or "").lower()
        allowed = [h.lower() for h in (getattr(self.cfg, "brightspace_hosts", ()) or ())]
        if not host or (allowed and not any(host == h or host.endswith("." + h) for h in allowed)):
            return None
        cookie_file = Path(str(self.cfg.token_dir)) / "cookies.json"
        if not cookie_file.exists():
            log.warning("linked file needs a session cookie; none stored: %s", href[:80])
            return None
        try:
            data = json.loads(cookie_file.read_text())
        except Exception:
            return None

        def _matches(domain: str) -> bool:
            d = (domain or "").lstrip(".").lower()
            return bool(d) and (host == d or host.endswith("." + d))

        jar = {c["name"]: c["value"] for c in data.get("cookies", [])
               if _matches(c.get("domain", ""))}
        try:
            r = httpx.get(href, cookies=jar, follow_redirects=True, timeout=60)
            if r.status_code != 200 or not r.content:
                return None
            if len(r.content) > self.cfg.max_file_size:
                return None
            ctype = (r.headers.get("content-type") or "").lower()
            if ctype.startswith("text/html"):
                # a login/error page, not a file
                return None
            return r.content
        except Exception as exc:
            log.warning("linked file fetch failed (%s): %s", href[:70], exc)
            return None

    def _head_linked_file(self, href: str) -> dict | None:
        """HTTP validators for a quickLink attachment href (session-cookie
        HEAD, following the redirect to the enforced URL). None on any guard
        failure, non-200 or missing validators — callers fall back to GET."""
        import urllib.parse as _up

        host = (_up.urlparse(href).hostname or "").lower()
        allowed = [h.lower() for h in (getattr(self.cfg, "brightspace_hosts", ()) or ())]
        if not host or (allowed and not any(host == h or host.endswith("." + h) for h in allowed)):
            return None
        cookie_file = Path(str(self.cfg.token_dir)) / "cookies.json"
        if not cookie_file.exists():
            return None
        try:
            data = json.loads(cookie_file.read_text())
        except Exception:
            return None

        def _matches(domain: str) -> bool:
            d = (domain or "").lstrip(".").lower()
            return bool(d) and (host == d or host.endswith("." + d))

        jar = {c["name"]: c["value"] for c in data.get("cookies", [])
               if _matches(c.get("domain", ""))}
        if not jar:
            return None
        try:
            r = httpx.head(href, cookies=jar, follow_redirects=True, timeout=30)
        except Exception:
            return None
        if r.status_code != 200:
            return None
        etag = r.headers.get("etag")
        last_modified = r.headers.get("last-modified")
        cl = r.headers.get("content-length")
        size = int(cl) if cl and cl.isdigit() else None
        if not etag and not (last_modified and size is not None):
            return None
        return {"etag": etag, "last_modified": last_modified, "size": size}

    def _download_assignment_attachments(self, course_id: int, org_unit: int, folder_id: int,
                                         folder_name: str, attachments: list,
                                         course_dir: Path) -> None:
        """Download dropbox folder attachments into Assignments/<name>/ and
        stamp each entry with its local asset path.

        Freshness: real attachments carry FileId + Size in the folder payload,
        compared against the lms_files record for the local path; quickLink
        attachments carry no size, so their enforced URL is HEADed and its
        ETag / Last-Modified + size compared. A mismatch, missing record or
        missing validators means fetch (and sha-compare)."""
        if not attachments:
            return
        adir = course_dir / "Assignments" / _safe_name(folder_name)
        adir.mkdir(parents=True, exist_ok=True)
        for at in attachments:
            fname = _safe_name(at.get("FileName") or at.get("LinkName")
                               or f"attachment-{at.get('FileId') or at.get('LinkId')}")
            dest = adir / fname
            rel = dest.relative_to(course_dir).as_posix()
            local = f"{course_dir.parent.name}/{course_dir.name}/{rel}"
            exists = dest.exists() and dest.stat().st_size > 0
            remote_id = (at.get("FileId") if at.get("FileId") is not None
                         else at.get("LinkId"))
            remote_size = at.get("Size")
            validators: dict | None = None
            need_fetch = not exists
            if not need_fetch:
                if at.get("FileId") is not None:
                    st = self.db.lms_file_state_full(local)
                    id_ok = st is not None and str(st["file_id"]) == str(remote_id)
                    size_ok = (remote_size is None or st is None
                               or st["size"] == remote_size)
                    need_fetch = not (id_ok and size_ok)
                elif at.get("Href"):
                    validators = self._head_linked_file(str(at["Href"]))
                    need_fetch = not self._remote_unchanged(local, validators)
            if need_fetch:
                body: bytes | None = None
                try:
                    if at.get("Href"):
                        body = self._fetch_linked_file(str(at["Href"]))
                    elif at.get("FileId") is not None:
                        resp = self.client.get_raw(
                            self.client.le(org_unit,
                                           f"/dropbox/folders/{folder_id}/attachments/{at['FileId']}"))
                        if resp.status_code == 200 and len(resp.content) > 0:
                            body = resp.content
                except Exception as exc:
                    log.warning("attachment fetch failed (%s): %s", fname, exc)
                    body = None
                if body:
                    dest.write_bytes(body)
                    self._maybe_convert_office(dest)
                    self.db.record_lms_file(
                        local, remote_id, len(body),
                        hashlib.sha256(body).hexdigest(),
                        etag=(validators or {}).get("etag"),
                        last_modified=(validators or {}).get("last_modified"))
            if not dest.exists() or dest.stat().st_size == 0:
                # Not a downloadable file (an external link, or a fetch that
                # failed): keep the entry so the UI can still offer the link.
                continue
            if dest.exists() and dest.stat().st_size > 0:
                at["local"] = local
                # register with the corpus so extraction + the AI's file tools
                # treat it like content (kind='assignment', source='brightspace')
                try:
                    sha = hashlib.sha256(dest.read_bytes()).hexdigest()
                    file_id, is_new, changed = self.db.upsert_file(
                        course_id, at["local"], "assignment", "brightspace",
                        sha, dest.stat().st_size)
                    if is_new:
                        self.stats["files_new"] += 1
                        self.deltas.append({"kind": "file_new", "path": at["local"],
                                            "course_id": course_id, "title": fname,
                                            "file_id": file_id, "node_id": None})
                    elif changed:
                        self.stats["files_changed"] += 1
                        self.deltas.append({"kind": "file_changed", "path": at["local"],
                                            "course_id": course_id, "title": fname,
                                            "file_id": file_id, "node_id": None})
                except Exception:
                    pass

    # D2L SubmissionStatus: 0 = not submitted, 1 = submitted, 2 = returned,
    # 3 = completed. The label is derived from the DATA as well, because a
    # folder can hold files while the status lags.
    _SUBMISSION_STATUS = {0: "not submitted", 1: "submitted", 2: "returned", 3: "completed"}

    def _sync_folder_submissions(self, course_id: int, org_unit: int, folder_id: int,
                                 folder_name: str, course_dir: Path
                                 ) -> tuple[str | None, str | None]:
        """Mirror what was handed in, and how it was marked.

        What the API returns is exactly what this account may see: its own
        submissions, or its group's on a group folder. Folders that forbid the
        read (403) are recorded as such rather than looking unsubmitted.

        Files land in Assignments/<folder>/Submissions/<submitter>/ so they are
        never confused with the brief, and the `Submissions/` path segment is
        the corpus tag the UI and retrieval use to tell one from the other.
        Returns the JSON to store, or None when the read failed outright (the
        upsert then keeps whatever it already had).
        """
        try:
            subs = self._folder_submissions(org_unit, folder_id)
        except Exception as exc:                      # noqa: BLE001 — one folder must not stop the rest
            msg = str(exc)
            if isinstance(exc, D2LError) and "403" in msg:
                log.info("dropbox folder %s submissions: no access", folder_id)
                return None, "no access"
            log.warning("dropbox folder %s submissions failed: %s", folder_id, msg[:80])
            return None, msg[:200]
        if isinstance(subs, dict):
            subs = [subs]
        if not isinstance(subs, list):
            return None, "unexpected submissions payload"

        records: list = []
        for s in subs:
            entity = s.get("Entity") or {}
            feedback = s.get("Feedback") or {}
            files: list = []
            for attempt in (s.get("Submissions") or []):
                by = (attempt.get("SubmittedBy") or {})
                submitter = by.get("DisplayName") or by.get("Identifier") or entity.get("DisplayName") or "unknown"
                for f in (attempt.get("Files") or []):
                    entry = {
                        "FileName": f.get("FileName") or f"file-{f.get('FileId')}",
                        "Size": f.get("Size"),
                        "submitted_by": submitter,
                        "submitted_at": attempt.get("SubmissionDate"),
                        "submission_id": attempt.get("Id"),
                        "FileId": f.get("FileId"),
                    }
                    local = self._save_submission_file(
                        course_id, org_unit, folder_id, folder_name, course_dir,
                        attempt.get("Id"), f.get("FileId"), submitter, entry["FileName"],
                        expected_size=f.get("Size"))
                    if local:
                        entry["local"] = local
                    files.append(entry)

            fb_files: list = []
            for f in (feedback.get("Files") or []):
                entry = {
                    "FileName": f.get("FileName") or f"feedback-{f.get('FileId')}",
                    "Size": f.get("Size"),
                    "submitted_by": "feedback",
                    "FileId": f.get("FileId"),
                }
                local = self._save_submission_file(
                    course_id, org_unit, folder_id, folder_name, course_dir,
                    None, f.get("FileId"), "feedback", entry["FileName"],
                    expected_size=f.get("Size"))
                if local:
                    entry["local"] = local
                fb_files.append(entry)

            status = s.get("Status")
            if feedback.get("Score") is not None:
                label = "graded"
            elif files:
                label = "submitted"
            else:
                label = self._SUBMISSION_STATUS.get(status, "unknown")
            records.append({
                "entity": entity.get("DisplayName") or entity.get("Name") or "",
                "entity_kind": (entity.get("EntityType") or "").lower(),
                "status": status,
                "status_label": label,
                "score": feedback.get("Score"),
                "completed_at": s.get("CompletionDate"),
                "submitted_at": max((f.get("submitted_at") or "" for f in files), default="") or None,
                "files": files,
                "feedback_files": fb_files,
                "feedback_text": ((feedback.get("Feedback") or {}).get("Text") or "").strip() or None,
                "rubric": feedback.get("RubricAssessments") or [],
            })
        return json.dumps(records), None

    def _folder_submissions(self, org_unit: int, folder_id: int):
        """One folder's submissions, as far as this account may see them.

        `.../submissions/` is the assessor view of a dropbox folder; a student
        account gets 403 from it on most folders (it only answers on folders
        where the LMS lets the learner see the folder's submission list).
        Brightspace exposes the learner's own view separately, at
        `.../submissions/mysubmissions/`, returning the same EntityDropbox
        shape — so a 403 on the general route falls back to that rather than
        declaring the folder unreadable. Only when BOTH refuse is the folder
        recorded as "no access".
        """
        general = self.client.le(org_unit, f"/dropbox/folders/{folder_id}/submissions/")
        try:
            return self.client.get(general)
        except D2LError as exc:
            if "403" not in str(exc):
                raise
            own = self.client.le(
                org_unit, f"/dropbox/folders/{folder_id}/submissions/mysubmissions/")
            return self.client.get(own)

    def _save_submission_file(self, course_id: int, org_unit: int, folder_id: int,
                              folder_name: str, course_dir: Path, submission_id,
                              file_id, submitter: str, filename: str,
                              expected_size=None) -> str | None:
        """Download one submission file; returns its corpus-relative path."""
        if file_id is None:
            return None
        base = course_dir / "Assignments" / _safe_name(folder_name) / "Submissions" \
            / _safe_name(submitter or "unknown")
        dest = base / _safe_name(filename)
        rel = dest.relative_to(course_dir).as_posix()
        local = f"{course_dir.parent.name}/{course_dir.name}/{rel}"
        # A student can resubmit under the SAME filename, and the file on disk
        # then no longer matches what the LMS holds. Compare the LMS's own
        # (FileId, Size) against what we recorded for this path; a mismatch —
        # or no record at all — means fetch it again.
        known_id, known_size = self.db.lms_file_state(local)
        size_ok = (expected_size is None or known_size is None
                   or int(known_size) == int(expected_size))
        already_current = (
            dest.exists() and dest.stat().st_size > 0 and known_id == file_id
            and size_ok
        )
        if not already_current:
            if submission_id is None:
                return None           # feedback files need their own endpoint
            try:
                resp = self.client.get_raw(self.client.le(
                    org_unit,
                    f"/dropbox/folders/{folder_id}/submissions/{submission_id}/files/{file_id}"))
                if resp.status_code != 200 or not resp.content:
                    return None
                base.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(resp.content)
                self._maybe_convert_office(dest)
            except Exception as exc:
                log.warning("submission file fetch failed (%s): %s", filename, exc)
                return None
        if not dest.exists() or dest.stat().st_size == 0:
            return None
        try:
            sha = hashlib.sha256(dest.read_bytes()).hexdigest()
            self.db.record_lms_file(local, file_id, dest.stat().st_size, sha)
            file_id_db, is_new, changed = self.db.upsert_file(
                course_id, local, "assignment", "brightspace",
                sha, dest.stat().st_size)
            if is_new:
                self.stats["files_new"] += 1
                self.deltas.append({"kind": "file_new", "path": local,
                                    "course_id": course_id, "title": filename,
                                    "file_id": file_id_db, "node_id": None})
            elif changed:
                self.stats["files_changed"] += 1
                self.deltas.append({"kind": "file_changed", "path": local,
                                    "course_id": course_id, "title": filename,
                                    "file_id": file_id_db, "node_id": None})
        except Exception:
            pass
        return local

    def sync_dropbox(self, course_id: int, org_unit: int) -> None:
        course = self.db.conn.execute(
            "SELECT term, code FROM courses WHERE id=?", (course_id,)).fetchone()
        if not course:
            return
        course_dir = self.cfg.data_root / course["term"] / course["code"].replace(" ", "")
        try:
            folders = self.client.get(self.client.le(org_unit, "/dropbox/folders/"))
        except D2LError:
            return
        # dropbox categories (Project/Labs) + lp group categories (group
        # assignments' "Project" category) so folders' ids become names
        categories: dict = {}
        try:
            for c in self.client.get(self.client.le(org_unit, "/dropbox/categories/")):
                categories[c.get("Id")] = c.get("Name")
        except D2LError:
            pass
        group_cats: dict = {}
        try:
            for g in self.client.get(self.client.lp(f"/{org_unit}/groupcategories/")):
                group_cats[g.get("GroupCategoryId")] = g.get("Name")
        except D2LError:
            pass
        # the user's team per group category — the "Group 29" prefix that
        # Brightspace shows on group assignments
        try:
            me = (self.client.get(self.client.lp("/users/whoami")) or {}).get("Identifier")
            for cat_id, cat_name in group_cats.items():
                try:
                    for g in self.client.get(self.client.lp(f"/{org_unit}/groupcategories/{cat_id}/groups/")):
                        # whoami Identifier is a string; enrollments are ints
                        if any(str(x) == str(me) for x in (g.get("Enrollments") or [])):
                            self.db.upsert_course_group(course_id, cat_name, g.get("Name"))
                            break
                except D2LError:
                    pass
        except D2LError:
            pass
        for f in folders:
            if f.get("IsCategory", False):
                continue
            # The LMS dropbox list omits "Instructions" entirely — the
            # assignment description lives in "CustomInstructions"
            # ({Text, Html}); the brightspace-mcp reads .Html there too.
            # Fall back to Instructions for D2L instances that still send it.
            desc = None
            for key in ("Instructions", "CustomInstructions"):
                obj = f.get(key)
                if isinstance(obj, dict):
                    desc = obj.get("Html") or obj.get("Text") or None
                    if desc:
                        break
            # rubrics ride inside the folder's Assessment object (D2L sends
            # the full rubric: criteria groups, levels, per-cell feedback)
            assessment = f.get("Assessment") or {}
            rubrics = assessment.get("Rubrics") or []
            attachments = list(f.get("Attachments") or [])
            # D2L also carries "LinkAttachments": quickLinks to course files and
            # to external pages, which the dropbox UI shows alongside real
            # attachments. Assignment 03's four files (the brief PDF, the
            # topology skeleton, the cwnd logger, the lab zip) live ONLY there —
            # reading Attachments alone reported the folder as having none.
            for la in (f.get("LinkAttachments") or []):
                attachments.append({
                    "LinkId": la.get("LinkId"),
                    "FileName": la.get("LinkName") or "link",
                    "Href": la.get("Href"),
                })
            attachments_known = "Attachments" in f or "LinkAttachments" in f
            prev_row = self.db.conn.execute(
                "SELECT attachments_json FROM assignments "
                "WHERE course_id=? AND brightspace_folder_id=?",
                (course_id, f.get("Id"))).fetchone()
            old_atts: list = []
            if prev_row and prev_row["attachments_json"]:
                try:
                    old_atts = json.loads(prev_row["attachments_json"]) or []
                except Exception:
                    old_atts = []
            if not attachments:
                # The folder LIST sometimes comes back without Attachments even
                # though the folder has them — ECE 4436A's Assignment 03 shows
                # four attachments in OWL and none reached us, while eight other
                # folders in this account synced theirs fine. Ask the folder's
                # own resource before concluding there are none.
                try:
                    detail = self.client.get(
                        self.client.le(org_unit, f"/dropbox/folders/{f.get('Id')}/"))
                    if isinstance(detail, dict) and "Attachments" in detail:
                        attachments = detail.get("Attachments") or []
                        attachments_known = True
                except Exception as exc:
                    log.warning("dropbox folder %s detail fetch failed: %s",
                                f.get("Id"), exc)
            if attachments:
                self._download_assignment_attachments(course_id, org_unit, f.get("Id"), f.get("Name"),
                                                      attachments, course_dir)
            # Attachments the folder no longer lists are flagged missing on
            # their previously recorded local path (kept on disk, never deleted).
            if attachments_known:
                def _att_key(a: dict):
                    return a.get("FileId") or a.get("LinkId") or a.get("FileName")
                old_by_key = {_att_key(a): a["local"] for a in old_atts
                              if isinstance(a, dict) and a.get("local")}
                new_locals = {a["local"] for a in attachments if a.get("local")}
                new_keys = {_att_key(a) for a in attachments}
                now_iso = datetime.datetime.now().isoformat(timespec="seconds")
                for k, old_local in old_by_key.items():
                    if old_local in new_locals:
                        self.db.set_file_missing_by_path(old_local, False, now_iso)
                    elif k not in new_keys:
                        self.db.set_file_missing_by_path(old_local, True, now_iso)
                for new_local in new_locals:
                    self.db.set_file_missing_by_path(new_local, False, now_iso)
            submissions_json, submissions_error = self._sync_folder_submissions(
                course_id, org_unit, f.get("Id"), f.get("Name") or "Assignment", course_dir)
            availability = f.get("Availability") or None
            assignment_id, _ = self.db.upsert_assignment(course_id, {
                "title": f.get("Name", "Assignment"),
                "description": desc,
                "due_at": f.get("DueDate"),
                "weight": None,
                "brightspace_folder_id": f.get("Id"),
                "url": dropbox_submit_url(self.cfg.base_url, org_unit, f.get("Id")),
                "rubrics_json": json.dumps(rubrics) if rubrics else None,
                "category": categories.get(f.get("CategoryId")),
                "group_category": group_cats.get(f.get("GroupTypeId")),
                "points": assessment.get("ScoreDenominator"),
                # [] means "read it, there are none"; None means "could not
                # read" and upsert_assignment keeps whatever it already has.
                "attachments_json": (json.dumps(attachments) if attachments
                                     else ("[]" if attachments_known else None)),
                "submissions_json": submissions_json,
                "availability_json": json.dumps(availability) if availability else None,
                # the dropbox folder names its grade item, so a score can link
                # back to the assignment exactly instead of by title
                "brightspace_grade_item_id": f.get("GradeItemId"),
            })
            # The read's OUTCOME, kept beside its data: submissions_json above is
            # None on any failure, so COALESCE leaves the last good mirror alone.
            if assignment_id:
                self.db.set_submissions_state(
                    assignment_id, submissions_error,
                    datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))

    # ── grades (read-only projection of the LMS gradebook) ───────────────
    def sync_grades(self, course_id: int, org_unit: int) -> None:
        """Pull the gradebook: item catalog, my values, and the final grade.

        Values are the only thing that must exist — a course with no gradebook
        answers 404 and is skipped. Items and the final grade are best-effort:
        a student who can read their own values may still not be allowed to
        read the item catalog (grades can be set to hide maximum points), and
        that must not lose the scores.

        The final grade arrives from its own endpoint as a grade object of its
        own (GradeObjectType 7), so it is stored like any other row rather than
        in a third table: one read path, no extra LMS call at read time.
        """
        from sync.grades import grade_type_name

        try:
            values = self.client.get(
                self.client.le(org_unit, "/grades/values/myGradeValues/"))
        except D2LError:
            return
        if not isinstance(values, list):
            return

        items: list = []
        catalog_ok = False
        try:
            got = self.client.get(self.client.le(org_unit, "/grades/"))
            if isinstance(got, list):
                items = got
                catalog_ok = True
        except D2LError:
            pass
        # Category names come from their own endpoint when the catalog omits
        # a category object that has children (an empty category has no value
        # row either, so this is the only place it can be seen).
        try:
            cats = self.client.get(self.client.le(org_unit, "/grades/categories/"))
            if isinstance(cats, list):
                known = {i.get("Id") for i in items}
                for cat in cats:
                    if cat.get("Id") not in known:
                        items.append({"Id": cat.get("Id"), "Name": cat.get("Name"),
                                      "GradeType": "Category",
                                      "Weight": cat.get("Weight")})
        except D2LError:
            pass
        try:
            final = self.client.get(
                self.client.le(org_unit, "/grades/final/values/myGradeValue"))
            if isinstance(final, dict) and final.get("GradeObjectIdentifier"):
                values = list(values) + [final]
        except D2LError:
            pass  # no final grade configured for this course — normal

        meta = {i.get("Id"): i for i in items if i.get("Id") is not None}
        seen: set[int] = set()
        changed = 0
        for v in values:
            if not isinstance(v, dict):
                continue
            raw_id = v.get("GradeObjectIdentifier")
            try:
                gid = int(raw_id)
            except (TypeError, ValueError):
                continue
            seen.add(gid)
            item = meta.get(gid) or {}
            raw_cat = item.get("CategoryId")
            try:
                parent = int(raw_cat) if raw_cat not in (None, 0) else None
            except (TypeError, ValueError):
                parent = None
            type_raw = item.get("GradeType", v.get("GradeObjectType"))
            comments = v.get("Comments") or {}
            item_row = self.db.upsert_grade_item(course_id, {
                "brightspace_grade_object_id": gid,
                "name": item.get("Name") or v.get("GradeObjectName") or "",
                "grade_type": grade_type_name(type_raw),
                "weight": item.get("Weight"),
                "max_points": item.get("MaxPoints") or v.get("PointsDenominator"),
                "parent_category_id": parent,
                "is_bonus": item.get("IsBonus"),
                "exclude_from_final": item.get("ExcludeFromFinalGradeCalculation"),
                "is_hidden": item.get("IsHidden"),
            })
            if item_row and self.db.upsert_grade_value(item_row, {
                "points_numerator": v.get("PointsNumerator"),
                "points_denominator": v.get("PointsDenominator"),
                "weighted_numerator": v.get("WeightedNumerator"),
                "weighted_denominator": v.get("WeightedDenominator"),
                "displayed_grade": v.get("DisplayedGrade"),
                "comments": comments.get("Text") if isinstance(comments, dict) else None,
                "last_modified": v.get("LastModified"),
            }):
                changed += 1
                self.stats["grade_values_changed"] += 1
                self.deltas.append({
                    "kind": "grade",
                    "course_id": course_id,
                    "title": item.get("Name") or v.get("GradeObjectName") or "",
                    "grade": v.get("DisplayedGrade"),
                })

        # Catalog rows with no value are still real (an ungraded assignment is
        # exactly what a student wants to see). Register them so the gradebook
        # shows what exists, not only what is scored.
        for gid, item in meta.items():
            if gid in seen:
                continue
            raw_cat = item.get("CategoryId")
            try:
                parent = int(raw_cat) if raw_cat not in (None, 0) else None
            except (TypeError, ValueError):
                parent = None
            self.db.upsert_grade_item(course_id, {
                "brightspace_grade_object_id": int(gid),
                "name": item.get("Name") or "",
                "grade_type": grade_type_name(item.get("GradeType")),
                "weight": item.get("Weight"),
                "max_points": item.get("MaxPoints"),
                "parent_category_id": parent,
                "is_bonus": item.get("IsBonus"),
                "exclude_from_final": item.get("ExcludeFromFinalGradeCalculation"),
                "is_hidden": item.get("IsHidden"),
            })
            seen.add(int(gid))

        dropped = 0
        # Only prune against a catalog we actually received. A 403 on /grades/
        # (an instructor can hide the item list while scores stay visible) would
        # otherwise delete every ungraded item and leave the course looking like
        # it has three assignments instead of twelve.
        if catalog_ok:
            dropped = self.db.drop_missing_grade_items(course_id, seen)
        if changed or dropped:
            print(f"    grades: {len(seen)} items, {changed} value(s) changed"
                  + (f", {dropped} dropped" if dropped else ""), flush=True)

    # ── news (announcements) ────────────────────────────────────────────
    def sync_news(self, course_id: int, org_unit: int) -> None:
        try:
            items = self.client.get(self.client.le(org_unit, "/news/"))
        except D2LError:
            return

        def author_of(n) -> str | None:
            # The LMS returns CreatedBy as int (user id) — handle both shapes
            created = n.get("CreatedBy")
            if isinstance(created, dict):
                return created.get("DisplayName")
            return None

        for n in items:
            body = (n.get("Body") or {}).get("Text", "")
            body_html = (n.get("Body") or {}).get("Html", "")
            is_new = self.db.upsert_announcement(course_id, {
                "brightspace_id": n.get("Id"),
                "title": n.get("Title", "(announcement)"),
                "body": body,
                "body_html": body_html,
                "author": author_of(n),
                "posted_at": n.get("StartDate"),
                "is_pinned": n.get("IsPinned", False),
            })
            if is_new:
                ann_row = self.db.conn.execute(
                    "SELECT id FROM announcements WHERE brightspace_id=?",
                    (n.get("Id"),)).fetchone()
                self.stats["announcements_new"] += 1
                self.deltas.append({"kind": "announcement",
                                    "course_id": course_id,
                                    "announcement_id": ann_row["id"] if ann_row else None,
                                    "title": n.get("Title"),
                                    "body": body[:800],  # excerpt for the digest
                                    "posted_at": n.get("StartDate")})
                # covered by this sync's delta — never re-digested via the backlog
                self.db.conn.execute(
                    "UPDATE announcements SET digested_at=datetime('now') WHERE course_id=? AND brightspace_id=?",
                    (course_id, n.get("Id")))
                self.db.conn.commit()

    # ── syllabus ────────────────────────────────────────────────────────
    def sync_syllabus(self, course_id: int, org_unit: int, course_dir: Path) -> None:
        try:
            data = self.client.get(self.client.le(org_unit, "/syllabus/"))
        except D2LError:
            return
        # data can be list of sections with Html, or plain JSON
        parts = []
        if isinstance(data, list):
            for s in data:
                html = s.get("Html") or s.get("Description") or ""
                parts.append(f"## {s.get('Title', '')}\n\n{html}")
        elif isinstance(data, dict) and data.get("Sections"):
            for s in data["Sections"]:
                parts.append(f"## {s.get('Title', '')}\n\n{s.get('Html', '')}")
        if parts:
            self._save_syllabus(course_id, course_dir, parts)
            self.db.audit("sync", "courses", course_id, "syllabus_saved")

    def _save_syllabus(self, course_id: int, course_dir: Path, parts: list) -> None:
        """Write syllabus.html + record a mining delta (dates may live only here).

        Accepts finished part strings (normal path) or raw section dicts
        (Title/Html) and builds the parts — one entry point for both."""
        if parts and isinstance(parts[0], dict):
            built = []
            for s in parts:
                html = s.get("Html") or s.get("Description") or ""
                built.append(f"## {s.get('Title', '')}\n\n{html}")
            parts = built
        (course_dir / "syllabus.html").write_text("\n\n".join(parts), encoding="utf-8")
        course = self.db.conn.execute(
            "SELECT term, code FROM courses WHERE id=?", (course_id,)).fetchone()
        rel = f"{course['term']}/{course['code'].replace(' ', '')}/syllabus.html"
        self.deltas.append({"kind": "syllabus", "path": rel, "course_id": course_id})

    def _maybe_convert_office(self, dest: Path) -> None:
        """Best-effort .pptx/.docx → sibling .pdf. Never raises."""
        try:
            if not getattr(self.cfg, "office_to_pdf", True):
                return
            if dest.suffix.lower() not in (".pptx", ".docx"):
                return
            convert_office_to_pdf(dest, timeout_s=getattr(self.cfg, "office_convert_timeout_s", 120))
        except Exception:
            pass

    # ── pdf-extractor (cloud engine by default; serialized queue after sync)
    def register_extraction(self, course_id: int, md: Path, src_row) -> None:
        """Register an extracted `.md` sibling so corpus steps can find it.
        Always marked processed — an `.md` is never extraction work.
        source='manual': the CHECK constraint allows only
        brightspace/recording/onedrive/manual; the row is system-registered."""
        import hashlib
        rel = str(md.relative_to(Path(self.cfg.data_root)))
        data = md.read_bytes()
        fid, _is_new, _changed = self.db.upsert_file(
            course_id, rel, "other", "manual",
            hashlib.sha256(data).hexdigest(), len(data),
            src_row["content_node_id"] if "content_node_id" in src_row.keys() else None)
        self.db.mark_processed(fid)

    def _write_md(self, md: Path, text: str) -> None:
        """Atomic utf-8 `.md` write (tmp + fsync + replace): a crash mid-write
        must never leave a short `.md` that looks complete."""
        tmp = md.with_suffix(".md.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                try:
                    import os
                    os.fsync(f.fileno())
                except OSError:
                    pass
        except Exception:
            # Never leave a half-written .tmp beside the target; re-raise so the
            # caller's try/except still sees the failure.
            tmp.unlink(missing_ok=True)
            raise
        tmp.replace(md)

    def _write_stub(self, course_id: int, pdf_path: Path, reason: str, src_row) -> None:
        """Leave a reason-stub `.md` for permanently-skipped files so the skip
        is visible (and grep-able) instead of silent."""
        md = pdf_path.with_suffix(".md")
        self._write_md(md, f"# SKIPPED: {reason}\n\nSource: {pdf_path.name}\n")
        self.register_extraction(course_id, md, src_row)
        print(f"  skipped ({reason}): {src_row['path']}", flush=True)

    def extract_pdf(self, file_row) -> bool:
        """PUT raw PDF to pdf-extractor → write .md beside it → mark processed.
        Original PDF is always kept for viewing. (No engine param — the
        pdf-extractor uses its cloud engine by default; local mode caused
        high CPU load on the host and was removed.)"""
        path = Path(self.cfg.data_root) / file_row["path"]
        # Content, not name: an extension-less PDF is still a PDF.
        if not path.exists() or not looks_like_pdf(path):
            self.db.mark_processed(file_row["id"])
            return False
        try:
            # Long PDFs (e-books, big slide decks) need a long PUT — the
            # worker is a single VLM at ~10s/page; a 148-page book takes
            # ~25 min. The old fixed 120s timed out and the pdf-extractor
            # dropped the in-flight job, so big files never extracted.
            size_mb = path.stat().st_size / (1024 * 1024)
            # fast path: DIGITAL PDFs carry an embedded text layer — PyMuPDF
            # extracts it in milliseconds, no OCR/VLM round-trip. Scans
            # return ~no text and fall through to the engine. pymupdf ships
            # in the image (requirements.txt).
            #
            # When pdf_extractor_url is set, the external parser handles
            # EVERYTHING (digital + scanned, better structure) — skip PyMuPDF
            # entirely. PyMuPDF is the zero-config default when no parser is
            # connected.
            if not self.cfg.pdf_extractor_url:
                text = extract_to_text(path, max_bytes=self.cfg.max_extract_size) or ""
                if len(text.strip()) > 200:
                    md = path.with_suffix(".md")
                    self._write_md(md, text)
                    self.register_extraction(file_row["course_id"], md, file_row)
                    self.db.mark_processed(file_row["id"])
                    excerpt = text[: self.cfg.digest_pdf_excerpt_chars]
                    self.deltas.append({"kind": "pdf_extracted", "path": str(md),
                                        "excerpt": excerpt})
                    return True
                # No text layer and no parser connected — nothing to do; the
                # file stays unprocessed for future retries.
                return False
            # else: external parser handles everything (incl. scans);
            # _scan_pages imports pymupdf itself when needed
            # external parser: send raw bytes, get markdown back
            timeout = 600 if size_mb > 2 else 300
            r = httpx.put(f"{self.cfg.pdf_extractor_url}/process",
                          content=path.read_bytes(),
                          # Name the document. pdf-parse reads the name from this
                          # header and falls back to "document.pdf" when it is
                          # absent, which is why every Campus document appeared as
                          # "document" in that service's job list.
                          headers={"X-Filename": path.name},
                          timeout=timeout)
            r.raise_for_status()
            data = r.json()
            content = data.get("page_content", "")
            if not content:
                # empty content = parser failed — do NOT mark processed so it's retried
                return False
            md = path.with_suffix(".md")
            self._write_md(md, content)
            self.register_extraction(file_row["course_id"], md, file_row)
            self.db.mark_processed(file_row["id"])
            excerpt = content[: self.cfg.digest_pdf_excerpt_chars]
            self.deltas.append({"kind": "pdf_extracted", "path": str(md),
                                "excerpt": excerpt})
            return True
        except Exception as e:
            print(f"  extract FAILED {file_row['path']}: {e!r}", flush=True)
            return False

    def _extract_doc(self, path: Path) -> bool:
        """Word .doc → text via antiword → .md sibling (the AI's
        content_read_file auto-falls-back to the .md sibling).

        Always rewrites the sibling: a .doc whose bytes changed in the LMS has
        processed=0 set, and skipping on 'md exists' kept the old text."""
        try:
            md = path.with_suffix(".md")
            text = extract_to_text(path, max_bytes=self.cfg.max_extract_size)
            if text and text.strip():
                self._write_md(md, text)
                return True
        except Exception as e:
            print(f"  extract FAILED {path}: {e!r}", flush=True)
        return False

    def _scan_pages(self, path: Path) -> int | None:
        """Page count of a PDF IF it's a scan (no embedded text layer);
        None for digital PDFs — those extract instantly via the PyMuPDF
        fast path and must never be skipped."""
        try:
            import pymupdf
            doc = pymupdf.open(path)
            pages = doc.page_count
            text = "".join(str(pg.get_text()) for pg in doc)
            doc.close()
            return pages if len(text.strip()) <= 200 else None
        except Exception:
            return None

    def run_extraction_queue(self, course_id: int | None = None) -> int:
        """Serialize extraction of unprocessed files (one at a time — the
        pdf-extractor worker is single and local engine is slow). Never
        blocks the sync critical path: called after digest."""
        done, failed, unsupported = 0, 0, 0
        rows = self.db.unprocessed_files(course_id) if course_id else \
            self.db.conn.execute("SELECT * FROM files WHERE processed=0").fetchall()
        total = len(rows)
        if total:
            print(f"\n── extraction ({total} file{'s' if total != 1 else ''}) ──", flush=True)
        for row in rows:
            path = Path(self.cfg.data_root) / row["path"]
            # LONG SCAN POLICY: scanned PDFs (no embedded text layer) past
            # the page threshold are skipped — local OCR runs ~2 min/page
            # and the extracted math text is the least reliable anyway.
            # Digital PDFs are never caught (text layer extracts instantly).
            # `extract --file` bypasses the queue and ignores the skip.
            # When an external parser is connected, it handles everything
            # (including long scans) — only apply this to local-OCR-only.
            # Content, not name: Brightspace sometimes strips the extension, and a
            # 153 KB course PDF arrived with no suffix at all. Without this it was
            # skipped as "unsupported type" and never extracted or indexed.
            is_pdf = path.suffix.lower() == ".pdf" or looks_like_pdf(path)
            if not self.cfg.pdf_extractor_url and is_pdf:
                pages = self._scan_pages(path)
                if pages is not None and pages >= self.cfg.long_scan_skip_pages:
                    self._write_stub(row["course_id"], path,
                                     f"scanned PDF, {pages} pages (>{self.cfg.long_scan_skip_pages} page OCR limit)", row)
                    self.db.mark_processed(row["id"])
                    print(f"  skipped long scan ({pages}p): {row['path']}", flush=True)
                    continue
            if path.suffix.lower() in (".pptx", ".docx"):
                # office → converted sibling pdf → existing pdf pipeline.
                # the converted pdf's .md lands at the office basename
                # (Lecture.pdf → Lecture.md == Lecture.pptx → Lecture.md).
                from sync.convert import converted_pdf_path as _cpp
                try:
                    pdf = convert_office_to_pdf(
                        path, timeout_s=getattr(self.cfg, "office_convert_timeout_s", 120))
                except Exception:
                    pdf = None
                pdf_path = pdf or _cpp(path)
                if pdf_path.exists() and pdf_path.stat().st_size > 0:
                    pdf_row = {k: row[k] for k in row.keys()}
                    pdf_row["path"] = str(pdf_path.relative_to(Path(self.cfg.data_root)))
                    if self.extract_pdf(pdf_row):
                        done += 1
                        print(f"  extracted (via pdf): {row['path']}", flush=True)
                    else:
                        self._write_stub(row["course_id"], path, "office pdf extraction failed", row)
                        failed += 1
                        self.extraction_failures.append(f"{row['path']}: office pdf extraction failed")
                else:
                    self._write_stub(row["course_id"], path, "office conversion failed", row)
                    failed += 1
                    self.extraction_failures.append(f"{row['path']}: office conversion failed")
                self.db.mark_processed(row["id"])
                continue
            if path.suffix.lower() == ".doc":
                if self._extract_doc(path):
                    done += 1
                    print(f"  extracted: {row['path']}", flush=True)
                    md = path.with_suffix(".md")
                    if md.exists():
                        self.register_extraction(row["course_id"], md, row)
                else:
                    self._write_stub(row["course_id"], path, "doc extraction failed", row)
                    self.extraction_failures.append(f"{row['path']}: doc extraction failed")
                self.db.mark_processed(row["id"])  # one attempt; .md sibling persists
                continue
            if not is_pdf:
                # Nothing to extract, and deliberately NO stub `.md`. A stub is
                # upserted by register_extraction as a real `files` row, so every
                # .zip/.mp4/.py mirrored as a first-class, searchable corpus
                # document whose entire content was "unsupported type". The skip
                # stays visible — printed here and counted in the summary below —
                # it just never becomes a file.
                unsupported += 1
                print(f"  skipped (unsupported type {path.suffix or 'no extension'}): "
                      f"{row['path']}", flush=True)
                self.db.mark_processed(row["id"])  # one attempt; nothing to extract
                continue
            if path.stat().st_size > self.cfg.max_extract_size:
                self._write_stub(row["course_id"], path,
                                 f"{path.stat().st_size} bytes over {self.cfg.max_extract_size} limit", row)
                self.db.mark_processed(row["id"])  # too big — skip permanently
                continue
            if self.extract_pdf(row):
                done += 1
                print(f"  extracted: {row['path']}", flush=True)
            else:
                failed += 1
                self.extraction_failures.append(f"{row['path']}: extraction failed")
        self.stats["pdfs_extracted"] = self.stats.get("pdfs_extracted", 0) + done
        if total:
            parts = [f"{done} extracted"]
            if failed: parts.append(f"{failed} failed")
            if unsupported: parts.append(f"{unsupported} skipped (unsupported type)")
            print(f"  → {', '.join(parts)}", flush=True)
        return done

    def _extraction_bg(self) -> None:
        """Detach extraction as its OWN process so it survives the sync CLI
        exiting. The pdf-extractor worker is single and slow (VLM page-by-
        page); the extract CLI pings ntfy when done."""
        try:
            # count pending files before spawning
            pending = self.db.conn.execute(
                "SELECT COUNT(*) FROM files WHERE processed=0").fetchone()[0]
            if pending:
                print(f"  extraction: {pending} file(s) pending → extraction.log", flush=True)
            log = self.cfg.data_root / "sync_logs" / "extraction.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a") as f:
                subprocess.Popen(
                    [sys.executable, "-u", "-m", "sync", "extract"],
                    cwd=str(Path(__file__).resolve().parent.parent),
                    stdout=f, stderr=subprocess.STDOUT,
                    start_new_session=True)
        except Exception as e:
            print(f"  extraction spawn failed: {e}")

    # ── autonomous mining ─────────────────────────────────────────────
    def course_has_mining_deltas(self, course_id: int) -> bool:
        """True when this sync produced anything worth mining for the course."""
        course = self.db.conn.execute(
            "SELECT term, code FROM courses WHERE id=?", (course_id,)).fetchone()
        prefix = f"{course['term']}/{course['code'].replace(' ', '')}/" if course else ""
        for d in self.deltas:
            if (d.get("path") or "").startswith(prefix):
                return True
            if d.get("kind") == "announcement" and d.get("course_id") == course_id:
                return True
        undig = self.db.conn.execute(
            "SELECT 1 FROM announcements WHERE course_id=? AND digested_at IS NULL LIMIT 1",
            (course_id,)).fetchone()
        if undig:
            return True
        return False

    def _call_miner(self, corpus: dict) -> dict:
        """One LLM call per course (with one retry). Never raises — returns empty
        mining on failure, but RECORDS it in self.mining_failures: a later sync
        does not retry this content (the delta gate keys on this run's deltas and
        on undigested announcements, and news is stamped digested when fetched),
        so a swallow here silently loses facts for good."""
        import json as _json
        from sync.mine import MINER_SYSTEM, _truncate_blocks, parse_miner_output
        ordered = sorted(corpus["blocks"], key=lambda b: 0 if b["kind"] == "outline" else 1)
        ordered = sorted(ordered, key=lambda b: -b.get("dates", 0) if b["kind"] == "other" else 0)
        kept = _truncate_blocks(ordered[:30], 55000)
        if not kept:
            print(f"  mining skipped for {corpus['code']}: corpus empty after truncation")
            return {"facts": [], "events": [], "exams": [], "assignment_updates": [],
                    "items": []}
        if len(kept) < len(ordered[:30]):
            print(f"  mining truncated for {corpus['code']}: {len(ordered[:30]) - len(kept)} block(s) dropped")
        prompt = (MINER_SYSTEM + f"\n\nTODAY: {corpus['today']}\nCOURSE: {corpus['code']} ({corpus['term']})\n"
                  f"CORPUS:\n{_json.dumps(kept, indent=1)}")
        last_err: Exception | None = None
        for attempt in (1, 2):
            try:
                endpoints = self.cfg.llm_endpoints()
                if not endpoints:
                    raise RuntimeError("no LLM endpoint configured")
                r = httpx.post(f"{endpoints[0]}/chat/completions",
                               headers=llm_headers(self.cfg),
                               json={"model": self.model,
                                     "messages": [{"role": "user", "content": prompt}],
                                     "temperature": 0.2},
                               # Honour the configured timeout. This was hardcoded
                               # to 180s while config asked for 900s, so a slow
                               # model hit the client deadline and produced zero
                               # facts that nobody ever noticed.
                               timeout=self.cfg.llm_request_timeout_s)
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
                self._last_miner_raw = content
                return parse_miner_output(content)
            except Exception as e:
                last_err = e
                if attempt == 1:
                    import time as _t
                    print(f"  mining attempt 1 failed for {corpus['code']} "
                          f"({type(e).__name__}: {str(e)[:200]}), retrying once…")
                    _t.sleep(2)
        self._last_miner_raw = None
        self.mining_failures.append(corpus["code"])
        print(f"  [warn] mining FAILED for {corpus['code']}: "
              f"{type(last_err).__name__}: {str(last_err)[:200]} — no facts "
              f"extracted, and this content will NOT be re-mined unless it changes")
        return {"facts": [], "events": [], "exams": [], "assignment_updates": [],
                "items": []}

    def mine_course(self, course_id: int, force: bool = False) -> dict:
        """Mine one course corpus and apply results (per-course => correct attribution)."""
        import time as _time
        from sync.mine import apply_mining, build_course_corpus
        empty = {"facts": 0, "events": 0, "exams": 0, "assignments": 0,
                 "items": []}
        if not force and not self.course_has_mining_deltas(course_id):
            return empty
        corpus = build_course_corpus(self.cfg, self.db, course_id)
        if not corpus["blocks"]:
            return empty
        mined = self._call_miner(corpus)
        course = self.db.conn.execute(
            "SELECT code FROM courses WHERE id=?", (course_id,)).fetchone()
        src = f"mine:{_time.strftime('%Y-%m-%d')}:{course['code'] if course else course_id}"
        out = apply_mining(self.db, course_id, mined, source=src,
                           ann_ids=corpus.get("ann_ids"),
                           raw=getattr(self, "_last_miner_raw", None))
        self.stats["facts_added"] = self.stats.get("facts_added", 0) + out["facts"]
        return out

    def extract(self, code: str | None = None, file_path: str | None = None,
                max_mb: float | None = None) -> int:
        """Extract PDFs to markdown. Filters: course code, specific file,
        or size cap. Keeps originals. Idempotent (processed files skipped)."""
        limit = (max_mb or self.cfg.max_extract_size / 1024 / 1024) * 1024 * 1024
        done, skipped, failed = 0, 0, 0
        if file_path:
            rel = str(Path(file_path).relative_to(self.cfg.data_root))
            rows = self.db.conn.execute(
                "SELECT * FROM files WHERE path=?", (rel,)).fetchall()
        else:
            q = "SELECT * FROM files WHERE kind='slide' OR kind='other'"
            if code:
                course = self.db.get_course_by_code(code)
                if not course:
                    print(f"Unknown course: {code}")
                    return 2
                q += f" AND course_id={course['id']}"
            rows = self.db.conn.execute(q).fetchall()
        for row in rows:
            path = Path(self.cfg.data_root) / row["path"]
            if path.suffix.lower() != ".pdf" or row["processed"]:
                continue
            if path.stat().st_size > limit:
                print(f"  skip (>{max_mb or self.cfg.max_extract_size/1024/1024:.0f}MB): {row['path']}")
                skipped += 1
                continue
            if self.extract_pdf(row):
                done += 1
                print(f"  extracted: {row['path']}")
            else:
                print(f"  FAILED: {row['path']}")
                failed += 1
        parts = [f"{done} extracted"]
        if skipped: parts.append(f"{skipped} skipped by size")
        if failed: parts.append(f"{failed} failed")
        print(f"Extract done: {', '.join(parts)}")
        return 0

    def run(self, code: str | None = None, dry_run: bool = False,
            trigger: str = "manual", run_id: int | None = None) -> int:
        # Callers that stream a live log reserve the row up front and pass its
        # id; standalone CLI runs still create their own.
        if run_id is None:
            run_id = self.db.start_sync(trigger)
        started_wall = datetime.datetime.now().isoformat(timespec="seconds")
        started_clock = time.monotonic()
        try:
            enrollments = self.fetch_enrollments()
            # get_course_by_code returns None for an unknown code. Wrapping that
            # in a list produced [None] -- truthy, so the "No course matched"
            # guard below never fired and the very next `course["code"]` raised
            # TypeError: 'NoneType' object is not subscriptable.
            if code:
                _course = self.db.get_course_by_code(code)
                courses = [_course] if _course else []
            else:
                courses = self.db.get_active_courses()
            if not courses:
                print("No course matched. Pass --code CS 1100A (or seed the course first)")
                return 2

            if not dry_run:
                self._notify(f"Sync started — {len(courses)} course(s)", "default")

            mining: dict[int, dict] = {}
            for course in courses:
                ou = self.match_course(enrollments, course["code"])
                if not ou:
                    print(f"  {course['code']}: NOT in enrollments (past term?) — skipping")
                    continue
                org_unit = ou["Id"]
                if not course["brightspace_org_unit_id"]:
                    self.db.link_org_unit(course["id"], org_unit)
                    self.db.audit("sync", "courses", course["id"], "link_org_unit",
                                  {"org_unit_id": org_unit})

                course_dir = self.cfg.data_root / course["term"] / course["code"].replace(" ", "")
                course_dir.mkdir(parents=True, exist_ok=True)
                print(f"  {course['code']} (orgUnit {org_unit})")

                if dry_run:
                    continue
                # snapshot stats before this course to compute per-course deltas
                _snap = {k: v for k, v in self.stats.items()}
                # ISOLATED per course. Previously these six calls were unguarded:
                # one transient LMS error — or a single bad row, e.g. a UNIQUE
                # collision in sync_news — propagated to the outer handler, marked
                # the whole run 'failed' and skipped every remaining course,
                # discarding their extraction and mining as well. A course that
                # still fails after the client's retry is recorded and skipped.
                try:
                    self.sync_content(course["id"], org_unit, course_dir)
                    self.sync_embedded(course["id"], org_unit, course_dir)
                    self.sync_module_media(course["id"], org_unit, course_dir)
                    self.sync_dropbox(course["id"], org_unit)
                    self.sync_grades(course["id"], org_unit)
                    self.sync_news(course["id"], org_unit)
                    self.sync_syllabus(course["id"], org_unit, course_dir)
                except Exception as e:
                    self.course_failures.append(
                        (course["code"], f"{type(e).__name__}: {str(e)[:200]}"))
                    print(f"    [warn] LMS sync failed for {course['code']}: "
                          f"{type(e).__name__}: {str(e)[:200]} — skipping this "
                          f"course, continuing with the rest", file=sys.stderr)
                    continue
                # foreground extraction + mining, per course (full context same run;
                # idle courses skip both via the mining gate)
                try:
                    self.run_extraction_queue(course["id"])
                except Exception as e:
                    print(f"    extraction failed for {course['code']}: {e}")
                try:
                    mined = self.mine_course(course["id"])
                except Exception as e:
                    print(f"    mining failed for {course['code']}: {e}")
                    mined = {"facts": 0, "events": 0, "exams": 0,
                             "assignments": 0, "items": []}
                mining[course["id"]] = mined
                if any(mined.get(k, 0) for k in ("facts", "events", "exams", "assignments")):
                    print(f"    → mined {course['code']}: +{mined['facts']} facts,"
                          f" +{mined['events']} events, +{mined['exams']} exams,"
                          f" backfilled {mined['assignments']} assignment(s)")
                # cache Brightspace-hosted images locally (best-effort; needs
                # session cookies from auth) so html renders offline
                try:
                    from tools.cache_images import cache_course_images
                    cache_course_images(self.cfg, self.db, course["id"])
                except Exception:
                    pass
                self.stats["courses_processed"] += 1
                # per-course summary
                d_files = self.stats["files_new"] - _snap["files_new"]
                d_changed = self.stats["files_changed"] - _snap["files_changed"]
                d_ann = self.stats["announcements_new"] - _snap["announcements_new"]
                d_grades = self.stats["grade_values_changed"] - _snap["grade_values_changed"]
                parts = []
                if d_files: parts.append(f"{d_files} new file{'s' if d_files != 1 else ''}")
                if d_changed: parts.append(f"{d_changed} changed")
                if d_ann: parts.append(f"{d_ann} announcement{'s' if d_ann != 1 else ''}")
                if d_grades: parts.append(f"{d_grades} new grade{'s' if d_grades != 1 else ''}")
                summary = ", ".join(parts) if parts else "no changes"
                print(f"    → {course['code']}: {summary}", flush=True)

            if not dry_run:
                # semantic corpus index (incremental — embeddings via the LLM
                # endpoint; best-effort: a blip there must never fail the sync)
                try:
                    from sync.search import rebuild as rebuild_index
                    idx = rebuild_index(self.cfg, self.db)
                    print(f"  index: {idx['chunks']} chunks ({idx['embedded_items']} embedded)")
                except Exception as e:
                    print(f"  index rebuild skipped: {e}")
                # extraction already ran per-course foreground (see loop above);
                # _extraction_bg is kept for manual `extract` use only.
                # memory card regen (only when something changed)
                if self.stats["facts_added"] > 0 or self.deltas:
                    try:
                        from agent.memory import regenerate_cards
                        regenerate_cards(self.cfg, self.db, courses=[c["id"] for c in courses])
                    except Exception as e:
                        print(f"  card regen skipped: {e}")
                self._notify(
                    f"Sync done — {self.stats['files_new']} new files, "
                    f"{self.stats['files_changed']} changed, "
                    f"{self.stats['announcements_new']} announcements, "
                    f"{self.stats['facts_added']} facts",
                    "green")
            # Status + a real error note. 'partial' was allowed by the schema but
            # nothing ever wrote it, so a run that skipped courses looked exactly
            # like a clean one. Mining failures are not recoverable either (the
            # delta gate will not revisit that content), so both go on the run.
            problems: list[str] = []
            if self.course_failures:
                problems.append("course sync failed for: " + "; ".join(
                    f"{code} ({err})" for code, err in self.course_failures))
            if self.mining_failures:
                problems.append(
                    "fact mining failed for: " + ", ".join(self.mining_failures)
                    + " — those facts were NOT extracted and will not be re-mined "
                      "unless the content changes")
            status = "partial" if self.course_failures else "ok"
            note = " | ".join(problems) if problems else None
            self.stats["events_added"] = sum(
                m.get("events", 0) for m in mining.values())
            self.stats["assignments_added"] = sum(
                m.get("assignments", 0) for m in mining.values())
            finished_wall = datetime.datetime.now().isoformat(timespec="seconds")
            report = build_report(
                run_id=run_id, started_at=started_wall, finished_at=finished_wall,
                duration_s=time.monotonic() - started_clock, trigger=trigger,
                status=status, stats=self.stats, courses=courses, deltas=self.deltas,
                mining=mining, course_failures=self.course_failures,
                mining_failures=self.mining_failures,
                extraction_failures=self.extraction_failures,
                # A branch of a course we could not read is a warning on the run,
                # not a failure: the rest of the sync is still valid.
                warnings=self.content_failures,
            )
            if not dry_run:
                self.write_run_artifacts(report)
            self.db.finish_sync(run_id, status, **self.stats,
                                **({"error": note} if note else {}))
            print(f"\nSync {status.upper()}: {json.dumps(self.stats)}")
            if note:
                print(f"[warn] {note}", file=sys.stderr)
            # post-sync verification: count files/nodes/announcements per course
            print("\n── verification ──")
            for course in courses:
                cid = course["id"]
                fc = self.db.conn.execute(
                    "SELECT COUNT(*) FROM files WHERE course_id=?", (cid,)).fetchone()[0]
                nc = self.db.conn.execute(
                    "SELECT COUNT(*) FROM content_nodes WHERE course_id=?", (cid,)).fetchone()[0]
                ac = self.db.conn.execute(
                    "SELECT COUNT(*) FROM announcements WHERE course_id=?", (cid,)).fetchone()[0]
                ec = self.db.conn.execute(
                    "SELECT COUNT(*) FROM files WHERE course_id=? AND processed=0", (cid,)).fetchone()[0]
                status = "✓" if fc > 0 or nc > 0 else "⚠ empty"
                pending = f" ({ec} pending extraction)" if ec else ""
                print(f"  {course['code']}: {fc} files, {nc} nodes, {ac} announcements {status}{pending}")
            print()
            return 0
        except D2LAuthError as e:
            # Auth failures must escape the engine's blanket handler so the
            # caller's auto-reauth can run. Record the failed row first (the
            # retry, if it succeeds, writes its own ok row), then re-raise so
            # trigger_sync re-authenticates — silent browser-profile login,
            # no Duo while the persisted cookies live — and retries.
            self.write_failure_log(run_id, str(e), trigger)
            self.db.finish_sync(run_id, "failed", error=str(e))
            print(f"Sync FAILED (auth): {e}", file=sys.stderr)
            raise
        except Exception as e:
            self.write_failure_log(run_id, str(e), trigger)
            self.db.finish_sync(run_id, "failed", error=str(e))
            print(f"Sync FAILED: {e}", file=sys.stderr)
            return 1

    def write_run_artifacts(self, report: SyncReport) -> None:
        """Write the per-run operational log and the current digest."""
        logs = self.cfg.data_root / "sync_logs"
        run_dir = logs / "runs" / datetime.datetime.now().strftime("%Y-%m-%d")
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / f"{report.run_id}.md"
        log_path.write_text(render_sync_log(report))
        self.db.conn.execute(
            "UPDATE sync_runs SET log_path=? WHERE id=?", (str(log_path), report.run_id))
        self.db.conn.commit()

        if report.status == "failed":
            return

        # A run that changed nothing still has something to say: the deadline
        # on Thursday and last week's announcement. Gather them before the
        # digest is built, since build_report works only from this run's deltas.
        from sync.standing import build_standing_cards
        try:
            report.standing = build_standing_cards(
                self.cfg, self.db.conn,
                skip=list(report.changes) + list(report.mined_items))
        except Exception as exc:
            log.warning("digest: standing context unavailable (%s: %s)",
                        type(exc).__name__, str(exc)[:200])
            report.standing = []

        from sync.digest import make_digest

        logs.mkdir(parents=True, exist_ok=True)
        markdown, generated_by = make_digest(self.cfg, self.model, report)
        (logs / "digest.md").write_text(markdown)
        # The container runs UTC and the browser does not know that. Stamp the
        # artifact explicitly as UTC so every consumer can convert it; a naive
        # '2026-11-29T10:03:14' was displayed as 10am for a 5am EST digest.
        meta = {"generated_at": datetime.datetime.now(datetime.timezone.utc)
                .isoformat(timespec="seconds"),
                "generated_by": generated_by}
        (logs / "digest.meta.json").write_text(json.dumps(meta))

    def write_failure_log(self, run_id: int, error: str, trigger: str) -> None:
        """Record a failed sweep without touching the last good digest."""
        now = datetime.datetime.now().isoformat(timespec="seconds")
        report = SyncReport(
            run_id=run_id, started_at=now, finished_at=now, duration_s=0.0,
            trigger=trigger, status="failed", courses_checked=0, courses_changed=0,
            stats={}, changes=[], failures=[error],
        )
        self.write_run_artifacts(report)

    def _notify(self, message: str, priority: str = "default") -> None:
        try:
            httpx.post(f"{self.cfg.ntfy_url}/campus",
                       content=message.encode(),
                       headers={"Priority": priority, "Title": "Campus"},
                       timeout=10)
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Campus Brightspace sync (H1 pilot)")
    ap.add_argument("--code", help="course code to sync (default: every active course)")
    ap.add_argument("--dry-run", action="store_true", help="enrollments + match only")
    ap.add_argument("--model", help="LLM model for the digest (default: config)")
    args = ap.parse_args()

    cfg = Config.load()
    store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)
    if store.needs_refresh():
        print("Token expired — auto-reauthenticating (approve Duo push)...")
        try:
            from sync.auth import auth
            auth(cfg, store)
            store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)
        except Exception as e:
            print(f"Auto-reauth failed: {e}")
            return 1

    def _do_auth():
        from sync.auth import auth as _auth
        _auth(cfg, store)

    client = D2LClient(cfg.base_url, store.load, on_auth_error=_do_auth)
    client.initialize()
    db = DB(cfg.db_path)
    engine = SyncEngine(cfg, db, client, model=args.model)
    try:
        return engine.run(code=args.code, dry_run=args.dry_run)
    finally:
        client.close()
        db.close()


def mine_main() -> int:
    """Backfill entry: mine existing corpora without downloading anything.
    No D2L client needed — mining reads the DB + on-disk markdown only."""
    ap = argparse.ArgumentParser(description="Mine course corpora into memory + schedule")
    ap.add_argument("--backfill", action="store_true", required=False,
                    help="mine even with no new sync deltas")
    ap.add_argument("--clean", action="store_true",
                    help="retire noise facts, regen cards, exit (no mining)")
    ap.add_argument("--code", help="course code to mine (default: all active)")
    ap.add_argument("--model", help="LLM model override (default: config llm_model)")
    args = ap.parse_args()
    if not args.backfill and not args.clean:
        ap.error("pass --backfill or --clean")

    cfg = Config.load()
    db = DB(cfg.db_path)
    from unittest.mock import MagicMock  # mining never touches the D2L client
    engine = SyncEngine(cfg, db, client=MagicMock(), model=args.model)
    try:
        if args.clean:
            from sync.mine import retire_noise_facts
            from agent.memory import regenerate_cards
            if args.code:
                course = db.get_course_by_code(args.code)
                if not course:
                    print(f"Unknown course: {args.code}")
                    return 2
                courses = [course]
            else:
                courses = db.conn.execute(
                    "SELECT * FROM courses WHERE is_active=1").fetchall()
            total = sum(retire_noise_facts(db, c["id"]) for c in courses)
            regenerate_cards(cfg, db, courses=[c["id"] for c in courses])
            print(f"retired {total} noise fact(s) across {len(courses)} course(s)")
            return 0
        if args.code:
            course = db.get_course_by_code(args.code)
            if not course:
                print(f"Unknown course: {args.code}")
                return 2
            courses = [course]
        else:
            courses = db.conn.execute(
                "SELECT * FROM courses WHERE is_active=1").fetchall()
        total = {"facts": 0, "events": 0, "exams": 0, "assignments": 0}
        for course in courses:
            out = engine.mine_course(course["id"], force=True)
            for k in total:
                total[k] += out[k]
            print(f"  {course['code']}: +{out['facts']} facts, +{out['events']} events,"
                  f" +{out['exams']} exams, backfilled {out['assignments']} assignment(s)")
        from agent.memory import regenerate_cards
        regenerate_cards(cfg, db, courses=[c["id"] for c in courses])
        print(f"mined {len(courses)} course(s): {total}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
