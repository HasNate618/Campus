"""Tool registry — schemas + handlers for the agent.

Families per DESIGN.md:
  harness_*   structured DB reads (dates, deadlines, facts)
  content_*   file access over the synced corpus (read, grep)
  mutate_*    audited actions (every write logs before/after to audit_log)
  <mcp>       tools discovered at runtime from the configured MCP server(s)
              (cfg.mcp_endpoints()) — e.g. trawl's search/read. None when no
              mcp_url/mcp_urls configured.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path

from sync.config import Config
from sync.db import DB
from sync.htmltext import anchors_to_text
from agent.timeutil import (fmt_local as _fmt_local, parse_harness_dt,
                            tz_name as _tz_name)

# The shell terminal_run executes in. `subprocess.run(shell=True)` uses /bin/sh,
# which is dash on this image, so a command written with bash syntax failed in ways
# that were hard to read: `diff <(sed ...) file` exited 2 with "Syntax error", and
# `[[ -d x ]] && a || b` printed "[[: not found" and then ran the b branch, which
# looks like a wrong answer rather than a shell problem. bash is in the image, so
# use it when present and fall back to /bin/sh only if it is ever absent.
_SHELL = "/bin/bash" if Path("/bin/bash").exists() else None

MAX_READ_BYTES = 200_000
# Byte budget for one page-addressed read. Sized so a targeted page range is
# always a single call, and so the largest document in the corpus (82 KB, ECE4436
# Chapter 01) is fetchable in three calls — measured: pages 1-29, then 30-57,
# then 58-73. rule 8's "ONE large call" promise holds for a page range, not for
# a whole book.
PAGE_READ_BUDGET = 32_000


def _norm(code: str) -> str:
    return re.sub(r"\s+", "", code or "").upper()


def _resolve_course(db: DB, code: str | None) -> int | None:
    if not code:
        return None
    if str(code).isdigit():
        # _coerce_int, not int(): the isdigit() guard makes this safe today, but
        # the module's rule is that no agent path raises on model input.
        row = db.conn.execute("SELECT id FROM courses WHERE id=?",
                              (_coerce_int(code, -1),)).fetchone()
        if row:
            return row["id"]
    row = db.conn.execute("SELECT id FROM courses WHERE code=?", (code,)).fetchone()
    if not row:
        row = db.conn.execute("SELECT id FROM courses WHERE code LIKE ?", (f"%{_norm(code)}%",)).fetchone()
    return row["id"] if row else None


def _require_course(db: DB, code: str | None) -> int | None:
    """Like _resolve_course but raises on an explicitly-given unknown code —
    a silent empty result for a typo'd course wastes a whole turn."""
    cid = _resolve_course(db, code)
    if code and cid is None:
        raise ValueError(f"Unknown course {code!r} — use a code like 'CS 1100A' or an id from harness_get_courses")
    return cid


def _rows_as_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


# ── handlers ────────────────────────────────────────────────────────────

def _assignment_state(d: dict, cfg: Config | None = None) -> str:
    """Single intuitive state: closed (availability ended) wins, then
    submitted/graded, then overdue, else open."""
    if d.get("closed"):
        return "closed"
    if d.get("status") in ("submitted", "graded"):
        return d["status"]
    # Compare INSTANTS, not strings. A naive local deadline ('...T23:59') used
    # to be compared against a UTC-now string with the same lexical shape,
    # flipping open/overdue by the UTC offset. parse_harness_dt gives every
    # stored shape a timezone before the comparison.
    due = parse_harness_dt(d.get("due_at"), cfg)
    if due is not None and due < datetime.datetime.now(datetime.timezone.utc):
        return "overdue"
    return "open"


def _rubric_text(rubrics: list) -> list[str]:
    """Compact human-readable rubric: criteria with their levels, points and
    per-level descriptions — small enough to survive the context window."""
    out = []
    for rb in rubrics:
        out.append(f"[{rb.get('Name')}]")
        for g in rb.get("CriteriaGroups") or []:
            gname = g.get("Name")
            if gname:
                out.append(f"  {gname}:")
            for crit in g.get("Criteria") or []:
                cells = crit.get("Cells") or []
                parts = []
                for li, lv in enumerate(g.get("Levels") or []):
                    pts = lv.get("Points")
                    cell = cells[li] if li < len(cells) else {}
                    txt = ((cell.get("Description") or {}).get("Text")
                           or (cell.get("Feedback") or {}).get("Text") or "").strip()
                    head = lv.get("Name") or ""
                    if pts is not None:
                        head += f" ({pts} pts)"
                    parts.append(f"{head}: {txt[:140]}" if txt else head)
                out.append(f"    - {crit.get('Name')} — " + " | ".join(parts))
    return out


def harness_list_assignments(db: DB, cfg: Config, args: dict) -> dict:
    # course is optional: omit it to aggregate across all courses
    course_id = _require_course(db, args.get("course"))
    q = """SELECT a.id, c.code, a.course_id, a.title, a.due_at, a.status, a.weight, a.notes,
                  a.description, a.url, a.category, a.group_category, a.points,
                  a.availability_json, a.rubrics_json, a.attachments_json
           FROM assignments a JOIN courses c ON c.id=a.course_id WHERE 1=1"""
    params = []
    if course_id:
        q += " AND a.course_id=?"
        params.append(course_id)
    if args.get("status"):
        q += " AND a.status=?"
        params.append(args["status"])
    days = _coerce_int(args.get("due_within_days"), 0)
    if days > 0:
        # lower bound too: only assignments due from now until now+N days
        q += " AND a.due_at IS NOT NULL AND a.due_at >= datetime('now') AND a.due_at <= datetime('now', ?)"
        params.append(f"+{days} days")
    detail = bool(args.get("assignment_id"))
    if detail:
        aid = _coerce_int(args.get("assignment_id"), -1)
        if aid < 0:
            return {"error": "assignment_id must be a number — get it from "
                             "harness_list_assignments"}
        q += " AND a.id=?"
        params.append(aid)
    q += " ORDER BY a.due_at"
    rows = db.conn.execute(q, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        av = _loads(d.pop("availability_json"), {})
        if not isinstance(av, dict):
            av = {}
        end = (av or {}).get("EndDate")
        d["closed"] = False
        if end:
            try:
                d["closed"] = datetime.datetime.fromisoformat(end.replace("Z", "+00:00")) < datetime.datetime.now(datetime.timezone.utc)
            except ValueError:
                pass
        # The model quotes due_at straight back to the user. Hand it the local
        # wall time with an explicit zone instead of a raw `...Z` string, which
        # it was rendering as the local deadline (a 5-hour error in EST).
        if d.get("due_at"):
            d["due_at_local"] = _fmt_local(d["due_at"], cfg)
            d["timezone"] = _tz_name(cfg)
        d["state"] = _assignment_state(d, cfg)
        rubrics = _loads(d.pop("rubrics_json"), [])
        if not isinstance(rubrics, list):
            rubrics = []
        d["rubrics"] = [rub.get("Name") for rub in rubrics]
        if detail:
            d["rubric_detail"] = _rubric_text(rubrics)
        atts = _loads(d.pop("attachments_json"), [])
        if not isinstance(atts, list):
            atts = []
        d["attachments"] = [{"name": at.get("FileName"), "local": at.get("local")}
                            for at in atts if isinstance(at, dict)]
        if d.get("group_category"):
            g = db.conn.execute("SELECT group_name FROM course_groups WHERE course_id=? AND category_name=?",
                                (d["course_id"], d["group_category"])).fetchone()
            d["group_name"] = g["group_name"] if g else None
        out.append(d)
    return {"assignments": out}


def harness_get_grades(db: DB, cfg: Config, args: dict) -> dict:
    """Standing + per-item grades from the LMS gradebook.

    Numbers come from `sync.grades.compute_standing` — the same function the
    Grades page and the digest use, so an answer here cannot disagree with what
    the student sees. `estimate` is true whenever the course has no released
    final grade: the `pct` is then "as of now", and `coverage_note` says how
    much of the course is actually in.
    """
    from sync.grades import read_course_grades

    course_id = _require_course(db, args.get("course"))
    if course_id is None:
        rows = db.conn.execute(
            "SELECT id, code, term FROM courses WHERE is_active=1 ORDER BY code").fetchall()
        out = []
        for r in rows:
            st = read_course_grades(db.conn, r["id"])
            if not st["rows"]:
                continue
            out.append({
                "course_id": r["id"], "code": r["code"],
                "pct": None if st["pct"] is None else round(st["pct"], 2),
                "method": st["method"],
                "estimated": not (st["final"] or {}).get("displayed_grade"),
                "final_grade": (st["final"] or {}).get("displayed_grade"),
                "coverage_note": st["coverage_note"],
                "link": f"/grades?course={r['id']}",
            })
        return {"courses": out, "count": len(out)}

    st = read_course_grades(db.conn, course_id)
    course = db.conn.execute(
        "SELECT code, term FROM courses WHERE id=?", (course_id,)).fetchone()
    items = []
    for row in st["rows"]:
        if row["reason"] == "final grade":
            continue
        items.append({
            "name": row["name"],
            "category": row["category"],
            "grade_type": row["grade_type"],
            "weight": row["weight"],
            "earned": row["points_numerator"],
            "out_of": row["points_denominator"],
            "pct": None if row["pct"] is None else round(row["pct"], 2),
            "displayed": row["displayed_grade"],
            "counts_toward_grade": row["counted"],
            "note": row["reason"],
        })
    return {
        "course_id": course_id,
        "code": course["code"] if course else None,
        "term": course["term"] if course else None,
        "pct": None if st["pct"] is None else round(st["pct"], 2),
        "method": st["method"],
        "estimated": not (st["final"] or {}).get("displayed_grade"),
        "final_grade": (st["final"] or {}).get("displayed_grade"),
        "graded_weight": st["graded_weight"],
        "total_weight": st["total_weight"],
        "coverage_note": st["coverage_note"],
        "items": items,
        "link": f"/grades?course={course_id}",
    }


def harness_sync_delta(db: DB, cfg: Config, args: dict) -> dict:
    """What changed on the last N syncs: run stats + the latest digest log."""
    limit = min(max(_coerce_int(args.get("limit"), 5), 1), 20)
    rows = db.conn.execute(
        "SELECT id, started_at, finished_at, status, trigger, courses_processed, "
        "files_new, files_changed, announcements_new, facts_added, pdfs_extracted, error "
        "FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    runs = _rows_as_dicts(rows)
    log = ""
    if runs:
        lp = db.conn.execute("SELECT log_path FROM sync_runs WHERE id=?", (runs[0]["id"],)).fetchone()
        if lp and lp["log_path"]:
            try:
                log = Path(lp["log_path"]).read_text(errors="replace")[-3000:]
            except OSError:
                pass
    return {"runs": runs, "latest_log": log}


def harness_get_announcements(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    q = """SELECT c.code, a.title, a.body, a.body_html, a.posted_at, a.author
           FROM announcements a JOIN courses c ON c.id=a.course_id WHERE 1=1"""
    params = []
    if course_id:
        q += " AND a.course_id=?"
        params.append(course_id)
    days = _coerce_int(args.get("days"), 0)
    if days > 0:
        q += " AND a.posted_at >= datetime('now', ?)"
        params.append(f"-{days} days")
    q += " ORDER BY a.posted_at DESC LIMIT 30"
    rows = db.conn.execute(q, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # body_html holds hyperlink targets; the plain `body` copy keeps only
        # the anchor label ("available here") and loses the URL.
        html_body = d.pop("body_html", None)
        d["body"] = _strip_html(html_body or d.get("body"))
        out.append(d)
    return {"announcements": out}


def _strip_html(body: str | None) -> str:
    """Announcement bodies are stored as raw HTML — convert to readable text."""
    import html as html_mod
    s = anchors_to_text(body)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</p>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_mod.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    return "\n".join(ln.strip() for ln in s.splitlines() if ln.strip())


def harness_get_facts(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    q = "SELECT fact, category, confidence, source, created_at FROM memory_facts WHERE is_active=1"
    params = []
    if course_id:
        q += " AND course_id=?"
        params.append(course_id)
    if args.get("category"):
        q += " AND category=?"
        params.append(args["category"])
    q += " ORDER BY id DESC LIMIT 40"
    rows = db.conn.execute(q, params).fetchall()
    return {"facts": _rows_as_dicts(rows)}


def harness_get_courses(db: DB, cfg: Config, args: dict) -> dict:
    rows = db.conn.execute(
        """SELECT c.code, c.name, c.term, c.instructor, c.is_pilot,
                  (SELECT COUNT(*) FROM assignments a WHERE a.course_id=c.id AND a.status IN ('open','in_progress')) AS open_assignments
           FROM courses c WHERE c.is_active=1 ORDER BY c.term, c.code"""
    ).fetchall()
    return {"courses": _rows_as_dicts(rows)}


def content_list_files(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    q = "SELECT path, kind, source, processed, size FROM files WHERE 1=1"
    params = []
    if course_id:
        q += " AND course_id=?"
        params.append(course_id)
    if args.get("kind"):
        q += " AND kind=?"
        params.append(args["kind"])
    q += " ORDER BY path LIMIT 100"
    rows = db.conn.execute(q, params).fetchall()
    return {"files": _rows_as_dicts(rows)}


def _coerce_int(value: object, default: int) -> int:
    """int() over model-supplied arguments, without ever raising out of a read.

    Global Constraint: agent paths return {"error": ...}, they don't throw.
    `"offset": null` and `"offset": "abc"` both reach here from the model, and
    raw int() on either escaped as a failed tool call (findings.harness.md M8).
    Nothing given (None) or not a recognised scalar keeps the default.
    """
    if isinstance(value, int):        # covers bool: True -> 1, False -> 0
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:           # model sent "abc"
            return default
    return default                    # None and every junk type


def _loads(raw: object, default):
    """json.loads over a stored column, without ever raising out of a read.

    rubrics_json / attachments_json / availability_json are written by sync, but
    one malformed value used to take down the whole assignment listing — the
    model then saw an error instead of the other ninety rows.
    """
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


_PAGES_SPEC_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


def parse_pages(spec: object) -> tuple[int, int]:
    """'57' or '57-60' -> (57, 60). Raises ValueError with a message the model
    can act on. Discrete sets ('57-59,62') are not supported by design: the
    caller makes a second call instead."""
    m = _PAGES_SPEC_RE.match(str(spec if spec is not None else ""))
    if not m:
        raise ValueError("pages must be 'N' or 'N-M' (e.g. '57' or '57-60')")
    # _coerce_int does the conversion inside its own try: this function's
    # contract is that it raises ValueError and nothing else.
    start = _coerce_int(m.group(1), -1)
    end = _coerce_int(m.group(2), start)
    if start < 1:
        raise ValueError("page numbers start at 1")
    if end < start:
        raise ValueError(f"page range {start}-{end} is inverted")
    return start, end


def _canonical_paths(db: DB, paths: list[str]) -> list[str]:
    """Map each path to its canonical copy and drop duplicates, order preserved.

    Same-source duplicates BOTH carry a `files` row (sync re-adds the duplicate
    on every run), so any listing built from that table offers the model two
    paths for one document. Resolving here keeps every surface pointing at the
    copy the index actually carries. See sync/dedupe.py.
    """
    from sync.dedupe import canonical_map, resolve
    mapping = canonical_map(db.conn)
    if not mapping:
        return paths
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        c = resolve(p, mapping)
        if c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def _suggest_paths(db: DB, requested: Path, limit: int = 3) -> list[str]:
    """Near-miss paths for a failed read, so the model can recover in one step
    instead of guessing again.

    Basename first: session 107 spent two of its six rounds on
    `2026F/SE 3316A/content/Slides/...` — wrong course-code spelling AND wrong
    directory — while the real file's basename matched exactly. Then the whole
    path with spaces stripped, because the corpus stores course codes without
    them ('SE3316A', not 'SE 3316A').

    Never raises: a suggestion failure must not mask the miss it was meant to
    explain, so any error degrades to "no suggestions" rather than a second
    exception stacked on top of the original one.
    """
    try:
        base = requested.name
        # Over-fetch: collapsing duplicates below can shrink the list, and a
        # suggestion that returns nothing is worse than useless after a miss.
        if base:
            rows = db.conn.execute(
                "SELECT path FROM files WHERE path LIKE ? ORDER BY path LIMIT ?",
                (f"%/{base}", limit * 3)).fetchall()
            if rows:
                return _canonical_paths(db, [r["path"] for r in rows])[:limit]
        rows = db.conn.execute(
            "SELECT path FROM files WHERE replace(path,' ','') = ? LIMIT ?",
            (str(requested).replace(" ", ""), limit)).fetchall()
        return _canonical_paths(db, [r["path"] for r in rows])[:limit]
    except Exception:
        return []


def _image_result(full: Path, rel: str, mime: str, note_extra: str = "") -> dict:
    """One picture file, read as a picture.

    The bytes are base64'd under `images[0].b64`; `run_turn` lifts them out into
    an image_url content part (the raw base64 never goes into the tool message
    text or the client's stored node). `content` stays an empty string so the
    normal read fields remain the same shape.
    """
    from agent.images import encode_image
    try:
        raw = full.read_bytes()
    except OSError as e:
        return {"error": f"cannot read {rel}: {e}"}
    enc_mime, b64 = encode_image(raw, mime)
    note = (f"this is an image ({enc_mime}, {len(raw)} bytes) — the picture itself "
            f"is attached to this turn; you can see it directly")
    if note_extra:
        note = f"{note_extra}; {note}"
    return {"path": rel, "kind": "image", "mime": enc_mime, "bytes": len(raw),
            "note": note, "content": "",
            "images": [{"path": rel, "mime": enc_mime, "b64": b64}]}


def _pdf_pages_as_images(pdf: Path, rel: str, args: dict, max_pages: int) -> dict:
    """Render requested PDF pages to PNG and attach them to the turn.

    Bounded two ways: at most `max_pages` pages per call (with a note naming
    the next range) and the encoding side downscales an oversized render. The
    page-range syntax matches the pages= reader, so the model does not have to
    learn a second address scheme.
    """
    from agent.images import encode_image, page_count, render_pdf_pages
    try:
        total = page_count(pdf)
    except ImportError:
        return {"error": "PDF page rendering is unavailable in this environment "
                         "(PyMuPDF is not installed)"}
    except Exception as e:
        return {"error": f"cannot open PDF {rel}: {e}"}
    if total < 1:
        return {"error": f"{rel} has no pages"}
    if args.get("pages") is None:
        start = end = 1
    else:
        try:
            start, end = parse_pages(args.get("pages"))
        except ValueError as e:
            return {"error": str(e)}
    if start > total:
        return {"error": f"page {start} does not exist — {rel} has {total} pages",
                "pagesInFile": total}
    end = min(end, total)
    capped = end - start + 1 > max_pages
    if capped:
        end = start + max_pages - 1
    try:
        rendered = render_pdf_pages(pdf, list(range(start, end + 1)))
    except Exception as e:
        return {"error": f"could not render {rel}: {e}"}
    images: list[dict] = []
    for pno, png in rendered:
        enc_mime, b64 = encode_image(png, "image/png")
        images.append({"path": rel, "page": pno, "mime": enc_mime, "b64": b64})
    if not images:
        return {"error": f"nothing rendered from {rel} for pages {start}-{end}"}
    note = (f"pages {start}-{end} of {total} rendered as pictures and attached to "
            f"this turn — you can see them directly")
    if capped:
        note += (f"; at most {max_pages} pages per call — ask for "
                 f'pages: "{end + 1}-{min(total, end + max_pages)}" to see more')
    return {"path": rel, "pageStart": start, "pageEnd": end, "pagesInFile": total,
            "currentPage": start, "offset": 0, "note": note, "content": "",
            "images": images}


def content_read_file(db: DB, cfg: Config, args: dict) -> dict:
    path = Path(args.get("path", ""))
    root = Path(cfg.data_root).resolve()
    # search_corpus returns refs like "overview/<node_id>" for module
    # landing pages — those live in the DB (content_nodes.description), not
    # on disk. Resolve them here so the model can read the full page after
    # a search hit ("I can't open overview/1892" was the original dead end).
    if str(path).startswith("overview/"):
        parts = str(path).split("/")
        nid = _coerce_int(parts[1], -1) if len(parts) > 1 else -1
        if nid < 0:
            return {"error": f"bad overview ref: {path}"}
        row = db.conn.execute(
            "SELECT course_id, title, description FROM content_nodes WHERE id=?",
            (nid,)).fetchone()
        if not row:
            return {"error": f"no content node {nid}"}
        # pages= addresses <!-- page N --> markers in a FILE; a module
        # description has none. Ignoring it silently made the model believe it
        # had read "page 2" when it had read the first N lines.
        if args.get("pages") is not None:
            return {"error": ("pages= needs a file with <!-- page N --> markers; "
                              "this is a module description — use offset/limit"),
                    "pagesInFile": None}
        desc = anchors_to_text(row["description"])
        desc = re.sub(r"<[^>]+>", " ", desc)
        desc = re.sub(r"\s+", " ", desc).strip()
        text = f"# {row['title']}\n\n{desc}"
        lines = text.splitlines()
        total = len(lines)
        offset = max(_coerce_int(args.get("offset"), 0), 0)
        limit = min(_coerce_int(args.get("limit"), 200), 1000)
        chunk = "\n".join(lines[offset:offset + limit])
        note = (f"lines {offset}-{min(offset + limit, total)} of {total} "
                f"(module description, HTML-stripped); use offset/limit to page")
        return {"path": f"overview/{nid}", "content": chunk,
                "offset": offset, "total_lines": total, "note": note}
    full = (root / path).resolve()
    if root not in full.parents and full != root:
        return {"error": "path must be under data_root"}
    # prefer the extracted .md sibling when given a .pdf (or when the file is binary)
    if not full.exists() or full.suffix.lower() not in (".md", ".txt", ".html"):
        sibling = full.with_suffix(".md")
        if sibling.exists():
            full = sibling
            path = sibling.relative_to(root)
        elif not full.exists():
            err: dict = {"error": f"file missing: {path}"}
            suggestions = _suggest_paths(db, path)
            if suggestions:
                err["did_you_mean"] = suggestions
                err["note"] = "use one of did_you_mean verbatim"
            return err
    # Same-source duplicate: both copies sit on disk, but only the canonical one
    # is indexed. Serve the canonical copy under its own path so the citation
    # chip, the search index and the file listing all name one document.
    requested: str | None = None
    from sync.dedupe import canonical_map, resolve
    _canon = resolve(str(path), canonical_map(db.conn))
    if _canon != str(path):
        requested = str(path)
        path = Path(_canon)
        full = (root / path).resolve()
        if not full.exists():
            err = {"error": f"file missing: {_canon}"}
            suggestions = _suggest_paths(db, Path(_canon))
            if suggestions:
                err["did_you_mean"] = suggestions
                err["note"] = "use one of did_you_mean verbatim"
            return err
    # ── pictures: the pixels are the content ────────────────────────────
    # Text-mode reads of an image returned binary noise, and a model that was
    # told "you can't read images" gave up on diagrams. The bytes ride out of
    # here as an image part instead (see agent/images.py).
    from agent.images import MAX_PAGES, image_mime
    mime = image_mime(full)
    if mime:
        if not full.exists():
            err = {"error": f"file missing: {path}"}
            suggestions = _suggest_paths(db, path)
            if suggestions:
                err["did_you_mean"] = suggestions
                err["note"] = "use one of did_you_mean verbatim"
            return err
        extra = (f"served from the canonical copy of this document "
                 f"(requested {requested})" if requested else "")
        return _image_result(full, str(path), mime, extra)
    # A PDF is pages of pictures as far as the model is concerned: there are no
    # `<!-- page N -->` markers to read, the bytes are binary, and a diagram or
    # a scan only exists as pixels. Render the requested page(s) to PNG and
    # attach them. A slide-deck .md whose PDF twin sits beside it renders its
    # page when the caller asks with as_image.
    as_image = bool(args.get("as_image"))
    if as_image or full.suffix.lower() == ".pdf":
        target = full if full.suffix.lower() == ".pdf" else full.with_suffix(".pdf")
        if not target.exists():
            return {"error": (f"no PDF to render as an image for {path} — "
                              f"as_image needs the file or its .pdf twin")}
        return _pdf_pages_as_images(target, str(path), args, MAX_PAGES)
    if args.get("pages") is not None:
        from agent.citations import (
            bound_pages, lines_for_pages, page_at_line, pages_in_file, read_window)
        try:
            start, end = parse_pages(args.get("pages"))
        except ValueError as e:
            return {"error": str(e)}
        # Pass 1: index the whole file (limit=0 keeps the window empty while
        # read_window still counts every line and collects every marker).
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                _, total, page_idx = read_window(fh, 0, 0)
        except OSError:
            return {"error": f"file missing: {path}"}
        available = pages_in_file(page_idx)
        if available is None:
            return {"error": ("this file has no page markers, so pages= is "
                              "unavailable; use offset/limit instead"),
                    "pagesInFile": None}
        if start > available:
            return {"error": (f"page {start} does not exist — this file has "
                              f"{available} pages"),
                    "pagesInFile": available}
        # Clamp an over-wide range BEFORE resolving it. Without this, "70-99" on
        # a 74-page deck resolves to EOF, delivers pages 70-74, and then claims
        # "budget reached — continue with 75-99": a lie that sends the model
        # after pages that do not exist.
        end = min(end, available)
        span = lines_for_pages(page_idx, start, end, total)
        if span is None:
            return {"error": f"page {start} is not present in this file",
                    "pagesInFile": available}
        first, last = span
        # Pass 2: fetch only the requested span.
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                window, _, _ = read_window(fh, first, last - first)
        except OSError:
            return {"error": f"file missing: {path}"}
        kept, _ = bound_pages(window, PAGE_READ_BUDGET)
        # `complete` is the honest signal for "did we drop part of the span": it
        # catches a page-boundary cut AND a first page that is itself larger than
        # the budget (which page-count arithmetic cannot see).
        complete = len(kept) == len(window)
        # Last delivered page comes from the index, not from block arithmetic —
        # block counts only equal page numbers when numbering is contiguous.
        delivered = (page_at_line(page_idx, first + len(kept) - 1)
                     if kept else start)
        note = (f"pages {start}-{delivered} of {available} "
                f"(lines {first}-{first + len(kept)})")
        if not complete:
            # Derive the continuation from the page INDEX, never from
            # `delivered + 1`. Arithmetic invents pages a numbering gap skipped
            # (markers 1,2,4 -> "3-4", whose read errors and wastes a turn) and
            # inverts when the range's own last page is what got cut (pages="1"
            # oversized -> "2-1"; pages="74" -> "75-74", past the deck). The
            # note is the contract prompt rule 8 tells the model to follow, so
            # every page it names must be readable back.
            next_pg = next((pg for ln, pg in page_idx
                            if ln > first + len(kept) - 1), None)
            has_more = next_pg is not None and next_pg <= end
            if delivered == start:
                note += ("; this page alone exceeds the byte budget — use "
                         "offset/limit to page within it")
                if has_more:
                    note += (f"; pages {next_pg}-{end} follow once it is "
                             f"fully read")
            elif has_more:
                note += (f"; byte budget reached — continue with "
                         f"pages: \"{next_pg}-{end}\"")
            else:
                note += ("; byte budget reached — more content follows; "
                         "use offset/limit")
        else:
            note += f"; requested {start}-{end}"
        # Page fields lead the dict: the cross-turn digest stores a PREFIX of the
        # serialized result, so anything after `content` never reaches the next
        # turn. currentPage mirrors the offset path and stops a range read from
        # being cited as its LAST page.
        out = {"path": str(path), "pageStart": start, "pageEnd": delivered,
               "pagesInFile": available, "currentPage": start,
               "offset": first, "total_lines": total,
               "truncated": not complete, "note": note,
               "content": "\n".join(kept)}
        if requested:
            out["requestedPath"] = requested
            out["note"] = (f"served from the canonical copy of this document "
                           f"(requested {requested}); {note}")
        return out
    # Explicit null is not the same as absent, and model-supplied junk is neither:
    # `args.get("offset", 0)` returns None for `"offset": null`, and int("abc")
    # raises — both escaped as failed tool calls (findings.harness.md M8). Coerce
    # instead of parsing.
    offset = max(_coerce_int(args.get("offset"), 0), 0)
    limit = min(_coerce_int(args.get("limit"), 200), 1000)
    # One streaming pass over the file. Slicing the first MAX_READ_BYTES and
    # splitting that made total_lines describe only the part that had been
    # read, so a large transcript looked like it ended at ~line 4000 and the
    # model could never page past it. Streaming keeps memory flat while
    # counting every line and collecting page markers for the whole file.
    page_idx: list[tuple[int, int]] = [(0, 1)]
    # Imported OUTSIDE the try: an import bound only inside it leaves every name
    # possibly-unbound for the `pages_in_file(page_idx)` call below the except.
    from agent.citations import page_at_line, pages_in_file, read_window
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            window, total, page_idx = read_window(fh, offset, limit)
        current_page = page_at_line(page_idx, offset)
    except Exception:
        # Existing body, unchanged — a read must never fail because citation
        # bookkeeping did.
        text = full.read_bytes()[:MAX_READ_BYTES].decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        total = len(all_lines)
        window = all_lines[offset:offset + limit]
        current_page = None
    chunk = "\n".join(window)
    truncated = len(chunk) > MAX_READ_BYTES
    if truncated:
        # windowing bounds the line count, not the bytes — one enormous line
        # can still blow past the read budget
        chunk = chunk[:MAX_READ_BYTES]
    available = pages_in_file(page_idx)
    # Metadata is written BEFORE `content`. The cross-turn digest stores a
    # PREFIX of the serialized result, so any field placed after the content
    # body never reaches the next turn — that is how pagesInFile, present and
    # correct here, was invisible to the model on the offset path.
    result: dict = {"path": str(path), "offset": offset, "total_lines": total}
    if available:
        result["pagesInFile"] = available
    if current_page:
        result["currentPage"] = current_page
    if truncated:
        result["truncated"] = True
    if offset >= total:
        result["note"] = f"offset {offset} is past the end — the file has {total} lines; read from offset 0"
    else:
        result["note"] = (f"lines {offset}-{offset + len(window)} of {total}; "
                          f"use offset/limit to page further")
    if requested:
        result["requestedPath"] = requested
        result["note"] = (f"served from the canonical copy of this document "
                          f"(requested {requested}); {result['note']}")
    result["content"] = chunk
    return result


# Read-time extraction budget. An upload's raw bytes are never rewritten and
# never extracted at upload time; this bounds the text handed to the model when
# a read finally asks for it.
EXTRACT_BUDGET = 120_000


def extract_file(db: DB | None, cfg: Config, args: dict) -> dict:
    """Extract text from a stored file the corpus cannot read as text.

    `db` is unused: extraction works from the file store alone, so callers
    (and tests) may pass None.

    The counterpart to content_read_file: that reads text the corpus already
    holds, this reaches into a raw upload (a PDF/DOCX/DOC attachment the model
    was pointed at by a path manifest). Read-only and never raising — the agent
    contract is {"error": ...} — and it never writes: the raw file stays exactly
    as uploaded, so the model can still choose to read the bytes itself.
    """
    from sync.extractors import extract_to_text

    rel = str(args.get("path", "") or "")
    if not rel:
        return {"error": "path is required"}
    root = Path(cfg.data_root).resolve()
    full = (root / rel).resolve()
    if root not in full.parents and full != root:
        return {"error": "path must be under data_root"}
    if not full.is_file():
        return {"error": f"file missing: {rel}"}
    # An uploaded picture has no text to extract — hand it over as a picture so
    # the model can look at it instead of being told it is unreadable.
    from agent.images import image_mime
    _mime = image_mime(full)
    if _mime:
        return _image_result(full, rel, _mime)
    text = extract_to_text(full)
    if text is None:
        return {"error": "no text extractable"}
    out: dict = {"path": rel, "text": text[:EXTRACT_BUDGET]}
    if len(text) > EXTRACT_BUDGET:
        out["truncated"] = True
        out["note"] = (f"showing the first {EXTRACT_BUDGET} of {len(text)} "
                       f"characters")
    return out


def _scan_without_rg(search_dir: Path, query: str) -> list[str]:
    """Filesystem fallback for when ripgrep is not installed (the container
    ships `rg`; a bare dev box may not).

    Kept out of content_grep's except block so the handler stays a handler —
    the filename filter is logic, not error handling. Unreadable files are
    skipped rather than aborting the whole search: one permission error used
    to escape content_grep entirely, because read_text sat bare inside the
    fallback with nothing guarding it.
    """
    needle = query.lower()
    out: list[str] = []
    try:
        candidates = sorted(search_dir.rglob("*"))
    except OSError:
        return out
    for p in candidates:
        if p.suffix.lower() not in (".md", ".txt"):
            continue
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            continue
        if needle in text.lower():
            out.append(f"{p}: (matched)")
    return out


def content_grep(db: DB, cfg: Config, args: dict) -> dict:
    """Case-insensitive regex grep over DOWNLOADED FILES on disk (content/,
    Assignments/, notes/) AND module descriptions (content_nodes.description,
    returned as overview/<node_id> refs) for a course. Returns path +
    snippet matches."""
    query = args.get("query", "")
    if not query:
        return {"error": "query required"}
    course_id = _resolve_course(db, args.get("course"))
    root = Path(cfg.data_root)
    search_dir = root
    if course_id:
        row = db.conn.execute("SELECT code, term FROM courses WHERE id=?", (course_id,)).fetchone()
        if row:
            search_dir = root / row["term"] / row["code"].replace(" ", "")
    if not search_dir.exists():
        return {"matches": [], "note": "no content dir yet"}
    try:
        out = subprocess.run(
            ["rg", "-i", "-m", "2", "--with-filename", "--line-number", query, str(search_dir)],
            capture_output=True, text=True, timeout=20,
        )
        lines = out.stdout.splitlines()[:40]
    except FileNotFoundError:
        lines = _scan_without_rg(search_dir, query)
    matches = []
    # cache page indices per file to avoid re-reading
    _page_cache: dict[str, list] = {}
    for ln in lines:
        try:
            # rg output: path:line_number:content or path:content
            path_part, rest = ln.split(":", 1)
            rel = path_part.replace(str(root) + "/", "")
            line_no = None
            content_part = rest
            # try to extract line number (first field after path)
            parts = rest.split(":", 1)
            if len(parts) == 2 and parts[0].strip().isdigit():
                line_no = int(parts[0].strip())
                content_part = parts[1]
            # Heterogeneous payload: path/snippet are str, page is an int page
            # number. A bare `dict` says so and matches this file's style
            # (`params: list`) — inferring dict[str, str] here is what made the
            # integer page assignment a type error.
            match: dict = {"path": rel, "snippet": content_part.strip()[:200]}
            # add page number if we have a line number and the file has page markers
            if line_no is not None and rel.endswith(".md"):
                try:
                    if rel not in _page_cache:
                        from agent.citations import build_page_index
                        full_path = root / rel
                        if full_path.exists():
                            _page_cache[rel] = build_page_index(
                                full_path.read_text(errors="replace").splitlines())
                        else:
                            _page_cache[rel] = []
                    if _page_cache.get(rel):
                        from agent.citations import page_at_line
                        match["page"] = page_at_line(_page_cache[rel], line_no)
                except Exception:
                    pass
            matches.append(match)
        except ValueError:
            continue
    # module descriptions live in the DB, not on disk — the model's go-to
    # tool for exact phrases must find them there too ("Email Response Time"
    # was lost because content_grep only scanned files)
    if course_id:
        q = "SELECT id, title, description FROM content_nodes WHERE course_id=? AND description IS NOT NULL"
        for r in db.conn.execute(q, (course_id,)):
            d = r["description"] or ""
            stripped = re.sub(r"<[^>]+>", " ", anchors_to_text(d))
            stripped = re.sub(r"\s+", " ", stripped)
            i = stripped.lower().find(query.lower())
            if i < 0:
                continue
            start = max(0, i - 100)
            end = min(len(stripped), i + len(query) + 100)
            snip = stripped[start:end].strip()
            matches.append({
                "path": f"overview/{r['id']}",
                "snippet": f"{r['title']}: …{snip}…",
            })
    # One document, one path: the duplicate's `files` row is still present, so a
    # grep matching both copies would cite the same document twice.
    from sync.dedupe import canonical_map, resolve as _resolve_path
    _mapping = canonical_map(db.conn)
    if _mapping:
        _seen: set[str] = set()
        _deduped: list[dict] = []
        for _m in matches:
            _p = _resolve_path(str(_m.get("path") or ""), _mapping)
            if _p in _seen:
                continue
            _seen.add(_p)
            _m["path"] = _p
            _deduped.append(_m)
        matches = _deduped
    return {"matches": matches[:20],
            "note": "paths relative to data_root; overview/<id> refs are module "
                    "descriptions (read them with content_read_file). "
                    "If a .pdf path is shown, prefer reading its .md sibling (extracted version)."}


def mutate_update_assignment(db: DB, cfg: Config, args: dict) -> dict:
    # id-first: duplicate titles exist (per-section dropboxes) so fuzzy title
    # matching can silently hit the wrong row. The id comes from
    # harness_list_assignments.
    if not args.get("id"):
        return {"error": "id is required — get it from harness_list_assignments (titles are not unique)"}
    course_id = _require_course(db, args.get("course"))
    aid = _coerce_int(args.get("id"), -1)
    if aid < 0:
        return {"error": "id must be a number — get it from harness_list_assignments"}
    q = "SELECT * FROM assignments WHERE id=?"
    params: list = [aid]
    if course_id:
        q += " AND course_id=?"
        params.append(course_id)
    row = db.conn.execute(q + " LIMIT 1", params).fetchone()
    if not row:
        return {"error": f"assignment id {args['id']} not found"}
    # The submission mirror is not the model's to edit, and pasting it into the
    # tool result (and into audit_log) bloats both: keep the columns that mutate.
    _KEEP = ("id", "course_id", "title", "due_at", "status", "weight", "notes",
             "description", "url", "category", "points")
    before = {k: row[k] for k in _KEEP if k in row.keys()}
    updates, params = [], []
    for field in ("due_at", "status", "notes"):
        if args.get(field) is not None:
            updates.append(f"{field}=?")
            params.append(args[field])
    if not updates:
        return {"error": "no fields to update (due_at/status/notes)"}
    params.append(row["id"])
    db.conn.execute(f"UPDATE assignments SET {', '.join(updates)}, updated_at=datetime('now') WHERE id=?", params)
    row2 = db.conn.execute("SELECT * FROM assignments WHERE id=?", (row["id"],)).fetchone()
    after = {k: row2[k] for k in _KEEP if k in row2.keys()}
    db.audit("ai", "assignments", row["id"], "update", {"before": before, "after": after})
    db.conn.commit()
    return {"updated": True, "assignment": after}


def mutate_add_fact(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    allowed = {"general", "scheduling", "grading", "course-policy", "prof-note", "exam", "assignment", "logistics"}
    category = args.get("category", "general")
    if category not in allowed:
        category = "general"
    import datetime
    try:
        confidence = float(args.get("confidence", 0.7))
    except (TypeError, ValueError):
        confidence = 0.7          # model sent junk; keep the documented default
    cur = db.conn.execute(
        """INSERT INTO memory_facts (course_id, fact, category, confidence, source)
           VALUES (?,?,?,?,?)""",
        (course_id, args.get("fact", ""), category,
         confidence, f"chat:{datetime.date.today().isoformat()}"),
    )
    db.audit("ai", "memory_facts", cur.lastrowid, "create", {"fact": args.get("fact"), "category": category})
    db.conn.commit()
    return {"created": True, "fact_id": cur.lastrowid}


def mutate_add_note(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    cur = db.conn.execute(
        "INSERT INTO notes (course_id, title, body_md, source) VALUES (?,?,?,'ai')",
        (course_id, args.get("title", "Note"), args.get("body", "")),
    )
    db.audit("ai", "notes", cur.lastrowid, "create", {"title": args.get("title"), "body": args.get("body", "")[:200]})
    db.conn.commit()
    return {"created": True, "note_id": cur.lastrowid}


def mutate_add_event(db: DB, cfg: Config, args: dict) -> dict:
    course_id = _resolve_course(db, args.get("course"))
    import uuid
    cur = db.conn.execute(
        """INSERT INTO events (course_id, kind, title, starts_at, ends_at, notes, ics_uid)
           VALUES (?,?,?,?,?,?,?)""",
        (course_id, args.get("kind", "personal"), args.get("title", ""),
         args.get("starts_at"), args.get("ends_at"), args.get("notes"), str(uuid.uuid4())),
    )
    db.audit("ai", "events", cur.lastrowid, "create", {"title": args.get("title"), "starts_at": args.get("starts_at")})
    db.conn.commit()
    return {"created": True, "event_id": cur.lastrowid}


def add_fact(db: DB, cfg: Config, args: dict) -> dict:
    """Write a durable fact to memory RIGHT NOW (mid-conversation). The fact
    joins the memory card + the quiz pool immediately. Source 'chat:…'."""
    fact = (args.get("fact") or "").strip()
    if not fact:
        return {"error": "fact is required — one atomic claim"}
    if len(fact) > 500:
        return {"error": "fact too long — keep it under 500 chars (one atomic claim, absolute dates)"}
    allowed = {"general", "scheduling", "grading", "course-policy",
               "prof-note", "exam", "assignment", "logistics"}
    category = args.get("category") or "general"
    if category not in allowed:
        return {"error": f"category must be one of: {', '.join(sorted(allowed))}"}
    cid = _resolve_course(db, args.get("course"))
    try:
        confidence = max(0.0, min(1.0, float(args.get("confidence") or 0.5)))
    except (TypeError, ValueError):
        confidence = 0.5
    dup = db.conn.execute(
        "SELECT id FROM memory_facts WHERE fact=? AND is_active=1", (fact,)).fetchone()
    if dup:
        return {"added": False, "reason": "already known", "fact_id": dup["id"]}
    cur = db.conn.execute(
        "INSERT INTO memory_facts (course_id, fact, category, confidence, source) VALUES (?,?,?,?,?)",
        (cid, fact, category, confidence, f"chat:{datetime.date.today().isoformat()}"))
    db.conn.commit()
    fid = cur.lastrowid
    db.audit("ai", "facts", fid, "add", {"fact": fact[:120], "category": category})
    # the memory card regenerates at sync time — trigger it now so the fact
    # shows up in the very next turn (deterministic, no model call)
    if cid:
        try:
            from agent.memory import regenerate_cards
            regenerate_cards(cfg, db, courses=[cid])
        except Exception:
            pass
    return {"added": True, "fact_id": fid}


def quiz_start(db: DB, cfg: Config, args: dict) -> dict:
    """Start a free-recall quiz over active memory facts. Blind-graded:
    every answer is graded against ONLY the fact — never the chat history
    or course material — so grades can't flatter. Returns the first
    question; the AI relays it, the user answers, then quiz_grade checks it
    and returns the next question."""
    db.conn.execute(
        """CREATE TABLE IF NOT EXISTS quiz_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, quiz_id TEXT NOT NULL,
            course_id INTEGER, fact_id INTEGER, question TEXT, answer_key TEXT,
            user_answer TEXT, grade TEXT, feedback TEXT, selection_json TEXT,
            created_at TEXT DEFAULT (datetime('now')), graded_at TEXT)""")
    cid = _resolve_course(db, args.get("course"))
    topic = args.get("topic")
    try:
        count = max(1, min(int(args.get("count") or 5), 10))
    except (TypeError, ValueError):
        count = 5
    q = "SELECT id, course_id, fact, category FROM memory_facts WHERE is_active=1"
    params: list = []
    if cid:
        q += " AND course_id=?"
        params.append(cid)
    if topic:
        q += " AND (category LIKE ? OR fact LIKE ?)"
        params += [f"%{topic}%", f"%{topic}%"]
    # skip facts quizzed in the last 7 days — the answers sit in the chat
    # history, so re-asking them would be trivial
    q += (" AND id NOT IN (SELECT fact_id FROM quiz_attempts"
          " WHERE graded_at IS NOT NULL AND created_at > datetime('now','-7 days'))")
    q += " ORDER BY RANDOM() LIMIT ?"
    params.append(count)
    facts = [dict(r) for r in db.conn.execute(q, params).fetchall()]
    if not facts:
        return {"error": "no quiz-able facts — the digest hasn't produced active facts yet (live term only), or everything recent was just quizzed"}
    # abandoned quizzes (started >30min ago, never graded) don't block the next
    db.conn.execute("DELETE FROM quiz_attempts WHERE graded_at IS NULL AND created_at < datetime('now','-30 minutes')")
    from agent.quiz import make_question
    quiz_id = uuid.uuid4().hex[:12]
    fact = facts[0]
    question = make_question(cfg, fact["fact"], fact["category"])
    db.conn.execute(
        "INSERT INTO quiz_attempts (quiz_id, course_id, fact_id, question, answer_key, selection_json) "
        "VALUES (?,?,?,?,?,?)",
        (quiz_id, fact["course_id"], fact["id"], question, fact["fact"],
         json.dumps([f["id"] for f in facts[1:]])))
    db.conn.commit()
    return {"quiz_id": quiz_id, "question": question, "position": 1, "total": len(facts)}


def quiz_grade(db: DB, cfg: Config, args: dict) -> dict:
    """Grade the latest unanswered quiz question (blind — the grader sees
    only the answer key + the user's words). Returns the grade, feedback,
    and the next question, or a summary when the quiz is done."""
    row = db.conn.execute(
        "SELECT * FROM quiz_attempts WHERE graded_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return {"error": "no active quiz question — call quiz_start first"}
    answer = (args.get("answer") or "").strip()
    if not answer:
        return {"error": "answer is required"}
    from agent.quiz import blind_grade, make_question
    grade, feedback = blind_grade(cfg, row["answer_key"], answer)
    db.conn.execute(
        "UPDATE quiz_attempts SET user_answer=?, grade=?, feedback=?, graded_at=datetime('now') "
        "WHERE id=?",
        (answer, grade, feedback, row["id"]))
    try:
        remaining = json.loads(row["selection_json"] or "[]")
    except (TypeError, ValueError):
        remaining = []            # a corrupt blob must not crash grading
    if not remaining:
        graded = db.conn.execute(
            "SELECT grade FROM quiz_attempts WHERE quiz_id=?", (row["quiz_id"],)).fetchall()
        correct = sum(1 for g in graded if g["grade"] == "correct")
        db.conn.commit()
        return {"grade": grade, "feedback": feedback, "done": True,
                "summary": f"{correct}/{len(graded)} correct"}
    nxt = db.conn.execute(
        "SELECT id, course_id, fact, category FROM memory_facts WHERE id=?", (remaining[0],)).fetchone()
    question = make_question(cfg, nxt["fact"], nxt["category"])
    db.conn.execute(
        "INSERT INTO quiz_attempts (quiz_id, course_id, fact_id, question, answer_key, selection_json) "
        "VALUES (?,?,?,?,?,?)",
        (row["quiz_id"], nxt["course_id"], nxt["id"], question, nxt["fact"],
         json.dumps(remaining[1:])))
    db.conn.commit()
    return {"grade": grade, "feedback": feedback, "done": False,
            "next_question": question}


def search_corpus(db: DB, cfg: Config, args: dict) -> dict:
    """Semantic search over the course corpus: extracted content, notes, work
    files, assignment attachments, announcements, syllabus, active facts AND
    MODULE DESCRIPTIONS (landing-page HTML — incl. office-hours tables and
    policies that never became files). Cohere embeddings + rerank via
    the configured LLM endpoint, with a lexical exact-phrase boost. Returns cited passages with
    file refs — read the full file with content_read_file. Prefer this over
    content_grep for module-landing text: content_grep only scans files on
    disk."""
    from sync.search import search as corpus_search
    query = args.get("query", "")
    if not query:
        return {"error": "query is required"}
    try:
        cid = _resolve_course(db, args.get("course"))
        hits = corpus_search(cfg, db, query, cid, top_k=args.get("top_k") or 5)
    except Exception as e:
        return {"error": f"search failed: {e}"}
    if not hits:
        return {"hits": [], "note": "no matches — try different wording or a broader query"}
    return {"hits": hits, "note": "read the matching file with content_read_file for full context"}


def file_edit(db: DB, cfg: Config, args: dict) -> dict:
    """Scoped edit: replace ONE unique snippet in a file. old_text must match
    exactly once — zero or multiple matches error out (retry with more
    surrounding context). Everything outside the matched region is untouched,
    so long documents can't drift. Audited with old/new excerpts."""
    rel = Path(args.get("path", ""))
    old = args.get("old_text", "")
    new = args.get("new_text", "")
    if not old:
        return {"error": "old_text is required — the exact text to replace"}
    root = Path(cfg.data_root).resolve()
    full = (root / rel).resolve()
    if root not in full.parents and full != root:
        return {"error": "path must be under data_root"}
    if any(part == "content" for part in rel.parts):
        return {"error": "content/ is read-only (sync owns it)"}
    if not full.exists():
        return {"error": f"file missing: {rel}"}
    text = full.read_text(encoding="utf-8", errors="replace")
    n = text.count(old)
    if n == 0:
        return {"error": "old_text not found — include more surrounding context (quote the exact lines)"}
    if n > 1:
        return {"error": f"old_text matches {n} times — include more surrounding context to make it unique"}
    before = hashlib.sha256(full.read_bytes()).hexdigest()
    full.write_text(text.replace(old, new, 1), encoding="utf-8")
    after = hashlib.sha256(full.read_bytes()).hexdigest()
    db.audit("ai", "files", None, "edit", {
        "path": str(rel), "before_sha": before, "after_sha": after,
        "old_excerpt": old[:200], "new_excerpt": new[:200]})
    return {"edited": True, "path": str(rel), "matches": 1}


def file_write(db: DB, cfg: Config, args: dict) -> dict:
    """Audited file write. path is relative to data_root; content/ is read-only.
    Notes convention: {TERM}/{CODE}/notes/YYYY-MM-DD-title.md; work files go in work/.
    Uploaded files live in uploads/ (read them with extract_file or shell tools)."""
    rel = Path(args.get("path", ""))
    root = Path(cfg.data_root).resolve()
    full = (root / rel).resolve()
    if root not in full.parents and full != root:
        return {"error": "path must be under data_root"}
    if any(part == "content" for part in rel.parts):
        return {"error": "content/ is read-only (sync owns it)"}
    before = full.read_bytes()[:64].hex() if full.exists() else None
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(args.get("content", ""))
    after = full.read_bytes()[:64].hex()
    db.audit("ai", "file", None, "write",
             {"path": str(rel), "head_sha_before": before, "head_sha_after": after})
    db.conn.commit()
    return {"written": str(rel), "bytes": full.stat().st_size,
            "note": "writes are audited (audit_log, actor=ai)"}


# ── terminal ────────────────────────────────────────────────────────────
# Runs inside the campus container (the jail): no docker socket, no host
# secrets, no /etc/nixos, no mounts outside the workspace. Blocklist +
# audit are accident-prevention and visibility, not a security boundary —
# the container IS the boundary.
TERMINAL_MAX_OUTPUT = 10_000  # chars returned to the model
TERMINAL_DEFAULT_TIMEOUT = 30
TERMINAL_MAX_TIMEOUT = 120

# denied commands / patterns (checked case-insensitively)
TERMINAL_BLOCKLIST = [
    r"\bsudo\b", r"\bsu\b", r"\bdocker\b", r"\bpodman\b", r"\bnixos-rebuild\b",
    r"\bsystemctl\b", r"\bjournalctl\b", r"\bshutdown\b", r"\breboot\b",
    r"\bmkfs\b", r"\bdd\b", r"\bchmod\b", r"\bchown\b", r"\bkill\b",
    r"rm\s+(-[a-z]*[rf][a-z]*\s+)+/",          # rm -rf /
    r"\.campus",                              # token dir (any variant) — off limits
    r"\.hippocampus",                         # legacy token dir name — off limits
    r"config\.yaml",                           # credentials (repo config)
    r"python\s+-m\s+sync\s+auth",              # no Duo spawns from chat
]
# write-class commands that must not touch synced content/
TERMINAL_WRITE_OPS = r"\b(rm|mv|cp|touch|tee|truncate|sed|echo|redirect)\b"
TERMINAL_CONTENT_GUARD = r"(^|/)content(/|$)"


def _audit(db: DB, action: str, detail: dict) -> None:
    db.audit("ai", "terminal", None, action, detail)
    db.conn.commit()


def terminal_run(db: DB, cfg: Config, args: dict) -> dict:
    cmd = args.get("command", "").strip()
    if not cmd:
        return {"error": "empty command"}
    low = cmd.lower()
    for pat in TERMINAL_BLOCKLIST:
        if re.search(pat, low):
            _audit(db, "blocked", {"command": cmd, "reason": f"blocklist: {pat}"})
            return {"error": f"blocked: command matches denied pattern {pat}"}
    # content/ write-guard: deny write-class commands whose args mention content/
    if re.search(TERMINAL_WRITE_OPS, low) and re.search(TERMINAL_CONTENT_GUARD, low):
        _audit(db, "blocked", {"command": cmd, "reason": "content/ is read-only"})
        return {"error": "blocked: content/ is read-only (sync owns it)"}

    root = Path(cfg.data_root).resolve()
    workdir = args.get("workdir") or str(root)
    wd = Path(workdir).resolve()
    if root not in wd.parents and wd != root:
        return {"error": "workdir must be under data_root"}
    if not wd.exists():
        return {"error": f"workdir does not exist: {workdir}"}

    timeout = min(_coerce_int(args.get("timeout_s"), TERMINAL_DEFAULT_TIMEOUT),
                   TERMINAL_MAX_TIMEOUT)
    try:
        p = subprocess.run(cmd, shell=True, executable=_SHELL, cwd=wd,
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        out = out[-TERMINAL_MAX_OUTPUT:]
        _audit(db, "run", {"command": cmd, "cwd": str(wd), "exit": p.returncode})
        return {"exit": p.returncode, "cwd": str(wd), "output": out}
    except subprocess.TimeoutExpired:
        _audit(db, "timeout", {"command": cmd, "cwd": str(wd), "timeout_s": timeout})
        return {"error": f"timed out after {timeout}s"}
    except Exception as e:
        return {"error": f"terminal failed: {e}"}


def course_map(db: DB, cfg: Config, args: dict) -> dict:
    """Full course structure in ONE call: modules → topics → their files
    (kind + extraction status). Use this before reading/grepping so you
    know what exists and where the real content lives."""
    course_id = _resolve_course(db, args.get("course"))
    if course_id is None:
        row = db.conn.execute("SELECT id FROM courses ORDER BY id LIMIT 1").fetchone()
        if not row:
            raise ValueError("No courses synced yet")
        course_id = row["id"]
    course = db.conn.execute(
        "SELECT code, name, term FROM courses WHERE id=?", (course_id,)).fetchone()
    nodes = db.conn.execute(
        """SELECT id, parent_id, title, node_type, topic_type, description
           FROM content_nodes WHERE course_id=? ORDER BY sort_order, id""",
        (course_id,)).fetchall()
    files = db.conn.execute(
        """SELECT id, path, kind, processed, content_node_id
           FROM files WHERE course_id=?""", (course_id,)).fetchall()
    by_parent: dict = {}
    for n in nodes:
        by_parent.setdefault(n["parent_id"], []).append(n)

    def fmt_file(f) -> str:
        name = Path(f["path"]).name
        tag = "extracted" if f["processed"] else (f["kind"] or "file")
        return f"{name} [{tag}]"

    lines = [f"# {course['code']} — {course['name']} ({course['term']})"]
    for mod in by_parent.get(None, []):
        lines.append(f"\n## {mod['title']}")
        if mod["description"]:
            d = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ",
                                         anchors_to_text(mod["description"]))).strip()
            lines.append(f"  landing: {d[:200]}")
        for t in by_parent.get(mod["id"], []):
            fs = [f for f in files if f["content_node_id"] == t["id"]]
            if fs:
                extra = " (" + ", ".join(fmt_file(f) for f in fs) + ")"
            elif t["topic_type"] == "link":
                extra = " [external link]"
            else:
                extra = ""
            lines.append(f"- {t['title']}{extra}")
    return {"course": course["code"], "map": "\n".join(lines)}


# ── registry ────────────────────────────────────────────────────────────

def _tool(name: str, description: str, handler, required: list | None = None, **props):
    """Build an OpenAI function schema without hand-counted braces."""
    return {
        "handler": handler,
        "schema": {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    **({"required": required} if required else {}),
                },
            },
        },
    }


TOOLS = {
    "harness_list_assignments": _tool(
        "harness_list_assignments",
        "List assignments. course is OPTIONAL — omit it to aggregate across all courses (e.g. 'what's due this week'). due_within_days = only assignments due from now until now+N days. Each row: id, code, title, due_at, state (open/closed/overdue/submitted/graded — use this, not status), points, category, group/group_name, description, rubric names, attachment paths. Pass assignment_id to get ONE assignment with rubric_detail (full criteria with levels + points).",
        harness_list_assignments,
        course={"type": "string"},
        status={"type": "string"},
        due_within_days={"type": "integer"},
        assignment_id={"type": "integer"},
    ),
    "harness_get_grades": _tool(
        "harness_get_grades",
        "Graded standing from the LMS gradebook. course OPTIONAL — omit it for every active course at once. Returns pct (null when nothing is graded), estimated (true when the course has no released final grade, so pct is 'as of now'), final_grade when the course released one, coverage_note (how much of the course's weight is actually graded — always quote it alongside the number), and items: name, category, weight, earned, out_of, pct, counts_toward_grade, note. Never compute a grade yourself: use this. If pct is null say it is not graded yet, and never infer a score from an assignment's status.",
        harness_get_grades,
        course={"type": "string", "description": "course code like 'SE 3309A' — omit for all courses"},
    ),
    "harness_sync_delta": _tool(
        "harness_sync_delta",
        "What changed on recent syncs: run stats (files new/changed, announcements, facts) and the latest digest log. Use to answer 'what changed since the last sync' without re-reading content.",
        harness_sync_delta,
        limit={"type": "integer", "description": "how many recent runs (default 5)"},
    ),
    "harness_get_announcements": _tool(
        "harness_get_announcements",
        "Get announcements (prof posts) for a course, optionally within N days.",
        harness_get_announcements,
        course={"type": "string"},
        days={"type": "integer"},
    ),
    "harness_get_facts": _tool(
        "harness_get_facts",
        "Get AI-extracted memory facts. course optional (omitting returns all incl. cross-course). category: general/scheduling/grading/course-policy/prof-note/exam/assignment/logistics.",
        harness_get_facts,
        course={"type": "string"},
        category={"type": "string"},
    ),
    "harness_get_courses": _tool(
        "harness_get_courses",
        "List all courses with open assignment counts.",
        harness_get_courses,
    ),
    "content_list_files": _tool(
        "content_list_files",
        "List synced files for a course (slides, readings, handouts...).",
        content_list_files,
        course={"type": "string"},
        kind={"type": "string"},
    ),
    "content_read_file": _tool(
        "content_read_file",
        "Read a text/markdown file or a picture from the synced corpus. Path is relative to data_root (e.g. '2026F/CS1100A/content/Course Overview/CS1100 2026 outline.md'). For lecture decks and PDF-derived files, address content by PAGE: pass pages=\"57\" or pages=\"57-60\". The result reports pagesInFile, pageStart/pageEnd, and — when the byte budget cuts a range — a note naming the exact pages to continue with. Use offset/limit (default 200 lines, max 1000) for files with no pages (no pagesInFile in the result). pages wins if both are given. Pictures: an image file (PNG/JPG) is returned as the picture itself, and a PDF's pages=\"4\" renders that page as a picture — both are attached to your context, so you can see them directly. On a slide-deck .md whose .pdf twin exists, add as_image=true to render the requested pages as pictures instead of text. Binary files (.pdf/.doc attachments) auto-fall-back to their extracted .md sibling when one exists.",
        content_read_file,
        required=["path"],
        path={"type": "string"},
        pages={"type": "string", "description": "page or range, e.g. '57' or '57-60'"},
        offset={"type": "integer", "description": "line offset"},
        limit={"type": "integer", "description": "max lines to return"},
        as_image={"type": "boolean", "description": "render the PDF (or a deck .md's .pdf twin) page(s) as pictures instead of text"},
    ),
    "extract_file": _tool(
        "extract_file",
        "Extract text from a stored file that content_read_file cannot read as text — a raw PDF, DOCX, or DOC upload. Path is relative to data_root (an attachment's manifest line gives it, e.g. '2026F/CS1100A/uploads/abc-slides.pdf'). Read-only and bounded: returns the text (truncated=true past the read budget) or an error when nothing is extractable (archives, unknown formats). An image file is returned as the picture itself. For a PDF whose text is thin (diagrams, scans), read the pages as pictures with content_read_file(path=..., pages=\"4\") instead. Prefer content_read_file for text/markdown the corpus already holds.",
        extract_file,
        required=["path"],
        path={"type": "string", "description": "path relative to data_root"},
    ),
    "course_map": _tool(
        "course_map",
        "Full course structure in ONE call: modules → topics → their files (kind + extraction status). ALWAYS start with this to understand the course before reading or grepping content.",
        course_map,
        course={"type": "string", "description": "course code, e.g. 'CS 1100A'"},
    ),
    "content_grep": _tool(
        "content_grep",
        "Search course content files (slides, outlines, notes) for a keyword. Returns matching file paths.",
        content_grep,
        required=["query"],
        query={"type": "string"},
        course={"type": "string"},
    ),
    "mutate_update_assignment": _tool(
        "mutate_update_assignment",
        "Update an assignment's due_at (ISO datetime), status, or notes. Audited. id is REQUIRED (get it from harness_list_assignments) — titles are not unique. Use when the user reports a change (extension, completion...).",
        mutate_update_assignment,
        required=["id"],
        course={"type": "string"},
        id={"type": "integer"},
        due_at={"type": "string", "description": "ISO 8601"},
        status={"type": "string", "enum": ["open", "in_progress", "submitted", "graded", "extended"]},
        notes={"type": "string"},
    ),
    "mutate_add_fact": _tool(
        "mutate_add_fact",
        "Store a durable fact the user stated or a prof said (extension, policy, exam info). Audited.",
        mutate_add_fact,
        required=["fact"],
        course={"type": "string"},
        fact={"type": "string"},
        category={"type": "string"},
        confidence={"type": "number"},
    ),
    "add_fact": _tool(
        "add_fact",
        "Write a durable fact to memory RIGHT NOW — use this mid-conversation when the user states a fact, corrects you, makes a decision, or relays something worth remembering (e.g. 'the final is cumulative', 'our team meets Thursdays', a prof's policy). The fact immediately joins the memory card + the quiz pool. One atomic claim per call, absolute dates (YYYY-MM-DD). Also useful when the user says 'remember this'.",
        add_fact,
        required=["fact", "category"],
        fact={"type": "string", "description": "the durable fact — one atomic claim, absolute dates"},
        category={"type": "string", "description": "one of: general, scheduling, grading, course-policy, prof-note, exam, assignment, logistics"},
        course={"type": "string", "description": "optional course code, e.g. 'CS 1100A'"},
        confidence={"type": "number", "description": "0-1 how sure you are (default 0.5)"},
    ),
    "quiz_start": _tool(
        "quiz_start",
        "Start a free-recall quiz over the course's active memory facts (blind-graded). After it returns the first question, ask the user; when they answer, call quiz_grade with their answer — never answer quiz questions for the user or show the answer key. Keep relaying each returned next_question and calling quiz_grade until done, then report the summary naturally.",
        quiz_start,
        course={"type": "string", "description": "optional course code, e.g. 'CS 1100A'"},
        topic={"type": "string", "description": "optional topic/category filter, e.g. 'project' or 'assignment'"},
        count={"type": "number", "description": "how many questions (default 5, max 10)"},
    ),
    "quiz_grade": _tool(
        "quiz_grade",
        "Grade the latest quiz question: blind-graded against the answer key only. Pass the user's exact answer. Returns the grade (correct/partial/wrong), feedback, and the next question, or a summary when the quiz is done.",
        quiz_grade,
        required=["answer"],
        answer={"type": "string", "description": "the user's answer to the current quiz question"},
    ),
    "search_corpus": _tool(
        "search_corpus",
        "Search over the course corpus (extracted lecture content, notes, work files, assignment attachments, announcements, syllabus, active facts). Lexical (substring + term-overlap) by default — no embeddings model needed; if embed_model/rerank_model are configured it ranks semantically and understands paraphrase. Returns top cited passages with file refs; follow up with content_read_file on the best ref for full context. Use when a question references specific material ('which lecture covered X', 'where does it say Y') that you can't locate by browsing.",
        search_corpus,
        required=["query"],
        query={"type": "string", "description": "the question or topic to find in the course material"},
        course={"type": "string", "description": "optional course code, e.g. 'CS 1100A'"},
        top_k={"type": "number", "description": "how many passages to return (default 5)"},
    ),
    "file_edit": _tool(
        "file_edit",
        "SCOPED edit of a file: replace ONE unique snippet (old_text must appear exactly once — include surrounding context to make it unique). Everything outside the snippet is untouched, so long docs can't drift. Prefer this over file_write for edits; use file_write to create or fully rewrite a file. Audited.",
        file_edit,
        required=["path", "old_text", "new_text"],
        path={"type": "string", "description": "path relative to data_root, e.g. '2026F/CS1100A/notes/2026-09-04-study.md' or an uploads/ path"},
        old_text={"type": "string", "description": "the exact existing text to replace (quote it verbatim, include neighbors if needed)"},
        new_text={"type": "string", "description": "the replacement text"},
    ),
    "file_write": _tool(
        "file_write",
        "Write a text file into the workspace (notes/, work/ or uploads/ per course — path relative to data_root, e.g. '2026F/CS1100A/notes/2026-09-01-project.md'). Audited. content/ is read-only. For binary uploads the user should use the Upload button, not this tool.",
        file_write,
        required=["path", "content"],
        path={"type": "string"},
        content={"type": "string"},
    ),
    "mutate_add_event": _tool(
        "mutate_add_event",
        "Add a calendar event (class/assignment/exam/personal). Audited.",
        mutate_add_event,
        required=["title", "starts_at"],
        course={"type": "string"},
        kind={"type": "string"},
        title={"type": "string"},
        starts_at={"type": "string"},
        ends_at={"type": "string"},
        notes={"type": "string"},
    ),
    "terminal_run": _tool(
        "terminal_run",
        "Run a bash command ONLY for file/workspace operations the user explicitly requested (create, edit, move files, run a script in work/, git in work/; uploaded files live in uploads/). NEVER use this to read or search course content — use content_read_file / content_grep for that. Runs under bash (bash syntax, process substitution and [[ ]] work). cwd defaults to data_root; blocklist + audit enforced; content/ is read-only; 30s default, max 120s.",
        terminal_run,
        required=["command"],
        command={"type": "string"},
        workdir={"type": "string", "description": "must be under data_root"},
        timeout_s={"type": "integer", "description": "1-120, default 30"},
    ),
}


def _mcp_handler(agent_name: str, raw_name: str, url: str | None = None):
    """Closure: dispatch a discovered MCP tool by name.

    ``agent_name`` is the (prefixed) name the agent sees; ``raw_name`` is the
    tool's original name on the server (what ``tools/call`` must send — the
    server does not know the agent-side prefix). ``url`` is the server this
    tool was discovered from; when None, cfg.mcp_endpoints() are tried in
    order (failover).
    """
    def handler(db: DB, cfg: Config, args: dict) -> dict:
        from .mcp import MCPClient
        if url:
            urls = [url]
        else:
            urls = cfg.mcp_endpoints()
        if not urls:
            return {"error": f"MCP tool '{agent_name}' unavailable: no mcp_url configured"}
        last_err = None
        for u in urls:
            try:
                client = MCPClient(u)
                client.connect()
                try:
                    return client.call_tool(raw_name, args)
                finally:
                    client.close()
            except Exception as e:
                last_err = e
        return {"error": f"mcp {agent_name} failed: {last_err}"}
    return handler


def _mcp_tool_entry(t: dict, url: str, prefix: str | None = None) -> tuple[str, dict]:
    """Build a TOOLS entry from one tools/list tool dict. Returns
    (resolved_name, entry). A name clashing with a built-in (or another MCP
    server's tool when merging) is prefixed to avoid shadowing it. ``prefix``
    (e.g. ``mcp2_``) is prepended when several MCP servers are configured so
    their tools stay distinguishable.
    """
    raw = t.get("name") or ""
    if not raw:
        raise ValueError("MCP tool missing 'name'")
    name = f"{prefix}{raw}" if prefix else raw
    if name in TOOLS or name in BUILTIN_TOOL_NAMES:
        name = f"mcp_{raw}" if not prefix else f"{prefix}{raw}_"
    schema = t.get("inputSchema") or t.get("schema") or {"type": "object", "properties": {}}
    props = dict(schema.get("properties") or {})
    required = [r for r in (schema.get("required") or []) if r in props]
    description = (t.get("description") or f"MCP tool '{raw}'").strip()
    # The agent sees the (prefixed) `name`; the handler must call the server
    # with the ORIGINAL `raw` name it actually exposes.
    entry = _tool(name, description, _mcp_handler(name, raw, url),
                  required=required or None, **props)
    # remember the source server + original tool name so the handler calls
    # the right endpoint with the right (un-prefixed) name
    entry["_mcp_url"] = url
    entry["_mcp_raw_name"] = raw
    return name, entry


def load_mcp_tools(cfg: Config) -> dict[str, dict]:
    """Discover tools exposed by the configured MCP server(s) and wrap each as
    a tool entry for the agent.

    Iterates every URL in ``cfg.mcp_endpoints()`` (single ``mcp_url`` or a
    list via ``mcp_urls``). With several servers, tools are prefixed
    ``mcp1_``, ``mcp2_``, … to keep them distinguishable. Returns ``{}`` when
    no MCP URL is configured (no external tools, zero network calls). Any
    discovery failure is logged and swallowed — a dead/unreachable MCP server
    must never break the agent; the built-in tools still work.
    """
    urls = cfg.mcp_endpoints()
    if not urls:
        return {}
    out: dict[str, dict] = {}
    multi = len(urls) > 1
    # Resolve a prefix per server: the server's own name (standard harness
    # convention, e.g. trawl -> trawl_search) is preferred. When two servers
    # share a name we disambiguate with an index (trawl_ / trawl_2_).
    name_prefixes: dict[str, int] = {}
    for idx, url in enumerate(urls, start=1):
        from .mcp import MCPClient
        client = MCPClient(url)
        try:
            client.connect()
            remote = client.list_tools()
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                "MCP tool discovery failed for %r: %s", url, e)
            continue
        finally:
            client.close()
        # server-name prefix (trawl_); blank name -> index fallback (mcp1_)
        prefix = MCPClient.tool_prefix(client.server_name)
        if not prefix:
            prefix = f"mcp{idx}_"
        elif multi:
            seen = name_prefixes.get(prefix, 0) + 1
            name_prefixes[prefix] = seen
            if seen > 1:
                prefix = f"{prefix.rstrip('_')}_{seen}_"
        for t in remote:
            try:
                n, entry = _mcp_tool_entry(t, url, prefix)
                out[n] = entry
            except Exception as e:  # skip a malformed tool def rather than crash
                import logging
                logging.getLogger(__name__).warning(
                    "skipping MCP tool %r: %s", t.get("name"), e)
    return out


# Names of built-in tools — used to de-conflict with discovered MCP tool
# names so an MCP server can't shadow a harness tool.
BUILTIN_TOOL_NAMES = set(TOOLS.keys())


# ── dynamic MCP tools ──────────────────────────────────────────────────────
# Discovered at startup from cfg.mcp_endpoints() (mcp_url or mcp_urls list).
# With no MCP URL configured this contributes nothing and makes no network
# calls — the built-in harness tools above are the entire surface. Discovery
# failures are swallowed so a dead MCP server never breaks the agent.
try:
    TOOLS.update(load_mcp_tools(Config.load()))
except Exception:
    import logging
    logging.getLogger(__name__).warning("MCP startup discovery failed", exc_info=True)

TOOL_SCHEMAS = [t["schema"] for t in TOOLS.values()]

# Opt-in tools: name -> the config flag that enables it. A tool listed here is
# absent from the schema list sent to the model unless its flag is true, and
# execute_tool refuses it even if the model calls it by name. terminal_run is
# the one tool that runs arbitrary commands, so it is off unless asked for.
OPT_IN_TOOLS: dict[str, str] = {"terminal_run": "terminal_enabled"}


def gated_tools_off(cfg: Config) -> set[str]:
    """Opt-in tools this config has not enabled."""
    return {name for name, flag in OPT_IN_TOOLS.items()
            if not getattr(cfg, flag, False)}


def tool_schemas(cfg: Config) -> list[dict]:
    """The tool list to send to the model: TOOL_SCHEMAS minus any opt-in tool
    the config has not enabled. Cheap enough to call per request."""
    off = gated_tools_off(cfg)
    if not off:
        return TOOL_SCHEMAS
    return [t["schema"] for name, t in TOOLS.items() if name not in off]


def execute_tool(name: str, args: dict, db: DB, cfg: Config) -> dict:
    entry = TOOLS.get(name)
    if not entry:
        return {"error": f"unknown tool: {name}"}
    if name in gated_tools_off(cfg):
        return {"error": (f"{name} is disabled; set {OPT_IN_TOOLS[name]}: true "
                          f"(CAMPUS_TERMINAL_ENABLED=1) to enable it")}
    try:
        return entry["handler"](db, cfg, args or {})
    except Exception as e:
        return {"error": f"{name} failed: {e}"}
