"""Read services — thin SQL over the harness DB, shaped for the frontend
contracts in web/src/types.ts. No logic beyond queries; the harness owns
logic (agent/) and mutations (mutate_* tools, audit_log).
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
from urllib.parse import quote
from pathlib import Path

from api.config import cfg, DB_PATH, SCHOOL_ROOT
from api.db import get_conn


def _rows(q: str, args: tuple = ()) -> list[dict]:
    with get_conn() as c:
        return [dict(r) for r in c.execute(q, args)]


def _row(q: str, args: tuple = ()) -> dict | None:
    rows = _rows(q, args)
    return rows[0] if rows else None


def _count(q: str, args: tuple = (), col: str = "n") -> int:
    """A COUNT(*) always yields a row, but `_row` types as `dict | None`.
    Keeping the subscript in one place means a None can never be indexed."""
    row = _row(q, args)
    return row[col] if row else 0


def _loads(raw: object, default):
    """json.loads over a stored column, without raising out of a read: one
    malformed *_json value used to fail the whole assignments listing with a
    JSONDecodeError instead of degrading to that single field."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


from agent.timeutil import fmt_local, now_local, sqlish_now, tz_name

def _now_iso() -> str:
    """UTC in SQLite's string shape, for lexical compares with stored due dates."""
    return sqlish_now()


# ── courses ─────────────────────────────────────────────────────────────
def list_courses(active_only: bool = True) -> list[dict]:
    q = """SELECT c.*,
        (SELECT COUNT(*) FROM files f WHERE f.course_id=c.id) AS file_count,
        (SELECT COUNT(*) FROM assignments a WHERE a.course_id=c.id) AS assignment_count,
        (SELECT started_at FROM sync_runs s WHERE s.status IN ('ok','partial')
           ORDER BY s.id DESC LIMIT 1) AS last_sync_at
        FROM courses c"""
    if active_only:
        q += " WHERE c.is_active=1"
    q += " ORDER BY c.term DESC, c.code"
    return _rows(q)


def get_course(course_id: int) -> dict | None:
    return _row("SELECT * FROM courses WHERE id=?", (course_id,))


# ── schedule ────────────────────────────────────────────────────────────
DAY_LETTERS = ["M", "Tu", "W", "Th", "F", "Sa", "Su"]
KIND_ORDER = {"LEC": 0, "LAB": 1, "TUT": 2}


def _int_or_zero(v) -> int:
    """int() that can never raise — malformed or absent values become 0."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _fmt_12h(t: str) -> str:
    """'11:30' -> '11:30 AM', '18:30' -> '6:30 PM'.

    Unparseable values come back unchanged rather than raising: a single
    malformed course_sessions row used to raise out of get_schedule() and 500
    the entire timetable endpoint instead of showing one odd entry.
    """
    parts = str(t or "").split(":")
    # isdecimal(), not isdigit(): "²".isdigit() is True but int("²") raises,
    # while int() accepts every character isdecimal() accepts. The guard is
    # therefore airtight rather than merely usually-right.
    if len(parts) != 2 or not parts[0].strip().isdecimal():
        return str(t or "")
    hour = _int_or_zero(parts[0].strip())
    mm = parts[1]
    return f"{hour % 12 or 12}:{mm} {'AM' if hour < 12 else 'PM'}"


def get_schedule() -> list[dict]:
    """Weekly timetable in the frontend ScheduleCourse[] contract
    (web/src/types.ts). One ScheduleBlock per (course, kind, section);
    meetings are the course_sessions rows."""
    rows = _rows(
        """SELECT c.id, c.code, c.name, c.units, c.class_nbr, c.instructor,
                  s.kind, s.section, s.day_of_week, s.start_time, s.end_time, s.room
           FROM courses c JOIN course_sessions s ON s.course_id = c.id
           ORDER BY c.term DESC, c.code, s.kind, s.day_of_week"""
    )
    courses: dict[int, dict] = {}
    for r in rows:
        course = courses.setdefault(r["id"], {
            "id": r["id"],
            "code": r["code"],
            "name": r["name"],
            "credit": f"{r['units']:.2f}",
            "mode": "In Person",
            "blocks": [],
        })
        key = (r["kind"], r["section"])
        block = next((b for b in course["blocks"]
                      if (b["type"], b["section"]) == key), None)
        if block is None:
            block = {
                "type": r["kind"],
                "section": r["section"] or "",
                "crn": _int_or_zero(r["class_nbr"]),
                "meetings": [],
            }
            if r["instructor"]:
                block["instructor"] = r["instructor"]
            course["blocks"].append(block)
        meeting = {
            "day": DAY_LETTERS[r["day_of_week"]],
            "start": _fmt_12h(r["start_time"]),
            "end": _fmt_12h(r["end_time"]),
        }
        if r["room"]:
            meeting["room"] = r["room"]
        block["meetings"].append(meeting)
    for course in courses.values():
        course["blocks"].sort(
            key=lambda b: (KIND_ORDER.get(b["type"], 9), b["section"]))
        for block in course["blocks"]:
            block["meetings"].sort(key=lambda m: DAY_LETTERS.index(m["day"]))
    return list(courses.values())


# ── course hub ──────────────────────────────────────────────────────────
def course_hub(course_id: int) -> dict | None:
    course = get_course(course_id)
    if not course:
        return None
    announcements = _rows(
        "SELECT * FROM announcements WHERE course_id=? ORDER BY posted_at DESC", (course_id,))
    events = events_next_days(7, course_id=course_id)
    assignments_upcoming = _rows(
        """SELECT * FROM assignments WHERE course_id=? AND due_at IS NOT NULL
           AND due_at >= datetime('now') ORDER BY due_at LIMIT 8""", (course_id,))
    # The dashboard never reads the submission mirror; shipping it was 6 KB of
    # nested rubric/feedback JSON per row.
    for a in assignments_upcoming:
        a.pop("submissions_json", None)
    memory_facts = _rows(
        "SELECT id, fact, category FROM memory_facts WHERE course_id=? AND is_active=1 "
        "ORDER BY id DESC LIMIT 12", (course_id,))
    recent_files = _rows(
        "SELECT * FROM files WHERE course_id=? ORDER BY id DESC LIMIT 8", (course_id,))
    stats = {
        "file_count": _count("SELECT COUNT(*) n FROM files WHERE course_id=?", (course_id,)),
        "assignment_count": _count("SELECT COUNT(*) n FROM assignments WHERE course_id=?", (course_id,)),
        "processed_files": _count("SELECT COUNT(*) n FROM files WHERE course_id=? AND processed=1", (course_id,)),
    }
    return {
        "course": course,
        "announcements": announcements,
        "events": events,
        "assignments_upcoming": assignments_upcoming,
        "memory_facts": memory_facts,
        "recent_files": recent_files,
        "stats": stats,
    }


# ── content / files ─────────────────────────────────────────────────────
def list_content_nodes(course_id: int) -> list[dict]:
    return _rows(
        "SELECT * FROM content_nodes WHERE course_id=? ORDER BY sort_order, id", (course_id,))


def list_files(course_id: int) -> list[dict]:
    rows = _rows("SELECT * FROM files WHERE course_id=? ORDER BY id", (course_id,))
    # Hide `.md` siblings from listings: the viewer loads them by path
    # derivation (Extracted-text toggle), so a files row would only duplicate
    # the entry. Orphan `.md`s (no same-stem brother row) stay visible.
    from pathlib import PurePosixPath
    have = set()
    for r in rows:
        p = PurePosixPath(r["path"] or "")
        if p.suffix.lower() != ".md":
            have.add((str(p.parent), p.stem))
    out = []
    for r in rows:
        p = PurePosixPath(r["path"] or "")
        if p.suffix.lower() == ".md" and (str(p.parent), p.stem) in have:
            continue
        out.append(r)
    return out


def list_file_topics(course_id: int) -> list[dict]:
    """file_topics rows for a course (one file displayed under many topics)."""
    return _rows(
        "SELECT ft.file_id, ft.topic_id FROM file_topics ft "
        "JOIN files f ON f.id = ft.file_id WHERE f.course_id=?",
        (course_id,))


def get_file(file_id: int) -> dict | None:
    return _row("SELECT * FROM files WHERE id=?", (file_id,))


def resolve_ref(course_id: int, ref: str) -> dict | None:
    """Map a harness ref (file path or overview/id) to UI navigation."""
    from sync.db import DB
    from agent.citations import resolve_ref as _resolve

    db = DB(DB_PATH)
    try:
        hit = _resolve(db, course_id, ref)
    finally:
        db.close()
    if hit:
        return hit

    # Not course material, so it may be a workspace file. A `[[file:path]]`
    # marker is written by the model with a data-root-relative path, which
    # never resolves through the corpus — resolve it here instead of 404-ing.
    # The client needs the COURSE-relative form to select the file in the
    # workspace tree, and it has no reliable way to derive it (it would have to
    # know the term/code prefix, and the tree path compared against the marker
    # path differ exactly in that prefix).
    course = get_course(course_id)
    if not course or not ref:
        return None
    for rel in (_strip_course_prefix(course, ref), ref):
        if not rel:
            continue
        try:
            full = _resolve_workspace(course, rel)
        except ValueError:
            continue
        if full.is_file():
            return {"kind": "workspace", "courseId": course_id, "ref": ref, "rel": rel}
    return None


def _strip_course_prefix(course: dict, ref: str) -> str | None:
    """`2026F/CS1100A/notes/x.md` -> `notes/x.md`, but only for THIS course."""
    prefix = f"{course['term']}/{course['code'].replace(' ', '')}/"
    return ref[len(prefix):] if ref.startswith(prefix) else None


def _read_text(path: Path, max_chars: int = 200_000) -> str:
    return path.read_bytes()[:max_chars].decode("utf-8", errors="replace")


CODE_EXTS = {
    ".cs", ".py", ".js", ".ts", ".tsx", ".sql", ".json",
    ".yaml", ".yml", ".sh", ".java", ".c", ".cpp",
}
DOWNLOAD_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz"}


def get_file_content(file_id: int) -> dict | None:
    """Content contract for the frontend:
    {'content': str, 'format': 'markdown'|'html'|'code'|'pdf'|'download',
     'rawUrl': str|null}
    """
    f = get_file(file_id)
    if not f:
        return None
    full = (SCHOOL_ROOT / f["path"]).resolve()
    if not full.exists():
        return None
    ext = full.suffix.lower()
    raw_url = f"/api/files/{file_id}/raw"
    if ext == ".pdf":
        # rawUrl ALWAYS (pdf.js viewer); content = extracted .md sibling
        # when present so processed PDFs render as markdown, else ''
        sibling = full.with_suffix(".md")
        content = _read_text(sibling) if sibling.exists() else ""
        return {"content": content, "format": "pdf", "rawUrl": raw_url}
    if ext in (".pptx", ".docx"):
        pdf = full.with_suffix(".pdf")
        if pdf.exists() and pdf.stat().st_size > 0:
            md_sibling = full.with_suffix(".md")
            content = _read_text(md_sibling) if md_sibling.exists() else ""
            return {"content": content, "format": "pdf", "rawUrl": f"/api/files/{file_id}/converted-pdf"}
        return {"content": "", "format": "download", "rawUrl": raw_url}
    if ext in DOWNLOAD_EXTS:
        return {"content": "", "format": "download", "rawUrl": raw_url}
    if ext in {".html", ".htm"}:
        return {"content": _read_text(full), "format": "html", "rawUrl": None}
    if ext in CODE_EXTS:
        return {"content": _read_text(full), "format": "code", "rawUrl": None}
    # .md/.txt/.markdown (and unknown types) — raw text, no sibling logic
    return {"content": _read_text(full), "format": "markdown", "rawUrl": None}


def get_file_raw_path(file_id: int) -> Path | None:
    f = get_file(file_id)
    if not f:
        return None
    full = (SCHOOL_ROOT / f["path"]).resolve()
    return full if full.exists() else None


def get_converted_pdf_path(file_id: int) -> Path | None:
    """Sibling .pdf for a .pptx/.docx file, or None."""
    f = get_file(file_id)
    if not f:
        return None
    full = (SCHOOL_ROOT / f["path"]).resolve()
    if full.suffix.lower() not in (".pptx", ".docx"):
        return None
    pdf = full.with_suffix(".pdf")
    return pdf if pdf.exists() and pdf.stat().st_size > 0 else None


# ── assignments / announcements ─────────────────────────────────────────
def _parse_assignment(r: dict) -> dict:
    for col, key in (("rubrics_json", "rubrics"), ("attachments_json", "attachments"),
                     ("availability_json", "availability"),
                     ("submissions_json", "submissions")):
        j = r.get(col)
        r[key] = _loads(j, None) if j else None
        r.pop(col, None)
    # the user's team name ("Group 29") for group assignments
    r["group_name"] = None
    if r.get("group_category"):
        g = _row("SELECT group_name FROM course_groups WHERE course_id=? AND category_name=?",
                 (r["course_id"], r["group_category"]))
        r["group_name"] = g["group_name"] if g else None
    # closed = the folder's availability window ended (no dates = open forever)
    av = r.get("availability") or {}
    end = av.get("EndDate")
    r["closed"] = False
    if end:
        try:
            d = datetime.datetime.fromisoformat(end.replace("Z", "+00:00"))
            r["closed"] = d < datetime.datetime.now(datetime.timezone.utc)
        except ValueError:
            pass
    return r


def _local_tz():
    """Configured timezone for calendar-day comparisons (None => naive)."""
    try:
        from zoneinfo import ZoneInfo
        from sync.config import Config
        return ZoneInfo(Config.load().timezone or "UTC")
    except Exception:
        return None


def _local_day(ts, tz) -> str:
    """Calendar day of a deadline in the user's timezone.

    Deadlines arrive in mixed forms: Brightspace sends UTC ISO ('...Z', which
    for a 23:59 local due time spills into the NEXT UTC day) while the miner
    writes naive local strings. Comparing raw string prefixes therefore misses
    duplicates that straddle midnight, so normalise first. Naive timestamps
    are already local wall-clock and pass through unchanged.
    """
    s = str(ts or "").strip()
    if not s:
        return ""
    try:
        if s.endswith("Z"):
            dt = datetime.datetime.fromisoformat(s[:-1]).replace(
                tzinfo=datetime.timezone.utc)
        else:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                return s[:10]
    except ValueError:
        return s[:10]
    if tz is not None:
        dt = dt.astimezone(tz)
    return dt.strftime("%Y-%m-%d")


def _dedupe_deadlines(rows: list[dict], title_key: str = "title",
                      date_key: str = "starts_at") -> list[dict]:
    """Collapse the same deadline that arrived from more than one store.

    `events_next_days` UNION ALLs assignments, exams and events, and one
    deadline is routinely present in two of them (the Brightspace sync writes
    `assignments`; the AI miner writes BOTH `assignments` and `events`).
    UNION ALL does not deduplicate, so the dashboard rendered each deadline
    twice. The miner also re-inserts with different punctuation, so an exact
    match is not enough — reuse the token/stem comparison the miner uses, and
    require the same course and the same LOCAL day so genuinely distinct
    deadlines (Lab 1 vs Lab 2, different dates) are never merged.

    Keeps the FIRST of each group, so the input order decides the winner: rows
    are sorted below to put an authoritative Brightspace folder ahead of a
    sentence the miner lifted from an announcement. Without that, `ORDER BY
    due_at` (a STRING) happened to sort the mined row first — '2026-12-06T23:59'
    < '2026-12-07T04:59:59.000Z' is the same local evening — and the real
    assignment with its submission folder and marks was the one discarded.
    """
    from sync.mine import _fact_dupes
    tz = _local_tz()

    def authority(r: dict) -> tuple:
        # A real dropbox folder beats a mined sentence; a known due time beats
        # none; then earliest due time.
        return (
            0 if r.get("brightspace_folder_id") else 1,
            0 if (r.get("source") == "brightspace") else 1,
            0 if r.get(date_key) else 1,
            str(r.get(date_key) or ""),
        )

    ordered = sorted(rows, key=authority)
    out: list[dict] = []
    days: list[str] = []
    for r in ordered:
        day = _local_day(r.get(date_key), tz)
        title = str(r.get(title_key) or "")
        dup = False
        for i in range(len(out)):
            if out[i].get("course_id") != r.get("course_id"):
                continue
            if days[i] != day:
                continue
            # Two DIFFERENT dropbox folders are two different submissions, even
            # on the same day and with overlapping names — that is exactly how
            # "Assignment 03" (team, 90 marks) and "Assignment 3: Individual
            # Report" (10 marks, submitted separately) are modelled in the LMS.
            f1, f2 = out[i].get("brightspace_folder_id"), r.get("brightspace_folder_id")
            if f1 and f2 and f1 != f2:
                continue
            if _fact_dupes(title, str(out[i].get(title_key) or ""), 0.6):
                dup = True
                break
        if not dup:
            out.append(r)
            days.append(day)
    return out


def list_assignments(course_id: int, upcoming_only: bool = False) -> list[dict]:
    q = "SELECT * FROM assignments WHERE course_id=?"
    args: tuple = (course_id,)
    if upcoming_only:
        q += " AND due_at IS NOT NULL AND due_at >= datetime('now')"
    q += " ORDER BY due_at"
    rows = [_parse_assignment(r) for r in _rows(q, args)]
    # The miner can insert the same assignment twice with different
    # punctuation ("Assignment 2 - Relational model/normalization" vs
    # "Assignment 2 — Relational Model / Normalization"), so collapse those.
    return _dedupe_deadlines(rows, date_key="due_at")


# ── grades (read-only projection of the LMS gradebook) ──────────────────

def course_grades(course_id: int) -> dict | None:
    """One course's standing + display rows. None when the course is unknown.

    The arithmetic is `sync.grades.compute_standing` — this only supplies the
    rows, so the API can never disagree with the agent or the digest.
    """
    from sync.grades import read_course_grades

    course = get_course(course_id)
    if not course:
        return None
    with get_conn() as conn:
        standing = read_course_grades(conn, course_id)
    return {"course_id": course["id"], "code": course["code"],
            "name": course["name"], "term": course["term"],
            "color": course.get("color"), **standing}


def grades_overview() -> dict:
    """Every active course's standing, for the global Grades page.

    One response for the whole page: the point of that page is the comparison,
    so it must not be six sequential requests. No cross-course average —
    averaging percentages across courses with different weight structures is
    meaningless, and it is the number a student would most want to believe.

    The list is exactly the sidebar's course list, in the sidebar's order
    (`term DESC, code`), including courses with no gradebook at all — a selector
    that hides courses the sidebar shows is its own small lie.
    """
    from sync.grades import read_course_grades

    courses = _rows(
        "SELECT id, code, name, term, color FROM courses WHERE is_active=1"
        " ORDER BY term DESC, code")
    out = []
    with get_conn() as conn:
        for course in courses:
            standing = read_course_grades(conn, course["id"])
            out.append({"course_id": course["id"], "code": course["code"],
                        "name": course["name"], "term": course["term"],
                        "color": course.get("color"), **standing})
    return {"courses": out}


# ── workspace (course file tree + audited text editor) ─────────────────
WRITABLE_WORKSPACE_DIRS = ("notes", "work", "uploads")
# One message for every writable-dir rejection: it is shown to the user and
# echoed to the agent, so it must not drift per call site.
READONLY_WORKSPACE_MSG = "read-only — only notes/, work/ and uploads/ are editable"
WORKSPACE_TEXT_SUFFIXES = {".md", ".txt", ".html", ".htm", ".json", ".yaml", ".yml",
                           ".csv", ".py", ".ts", ".tsx", ".js", ".css", ".nix", ".sh"}
WORKSPACE_READ_CAP = 200_000
WORKSPACE_WRITE_CAP = 512_000
# Upload guard rails (not product caps): refuse only on runaway size or a disk
# floor. The DB shares this volume, so a full disk is an outage; extraction is
# bounded separately, at read time.
UPLOAD_MAX_BYTES = 2 * 1024 ** 3
UPLOAD_MIN_FREE_BYTES = 512 * 1024 ** 2


def course_dir(course: dict) -> Path:
    return SCHOOL_ROOT / course["term"] / course["code"].replace(" ", "")


def _asset_url(course: dict, rel: str) -> str:
    """Public URL for a workspace file.

    Each segment is percent-encoded but the `/` separators stay literal: the
    route is `/api/assets/{rel_path:path}`, so an encoded separator would not
    match. Interpolating the raw path (as this did before) produced broken
    links for any filename containing `#` or `?`.
    """
    prefix = f"{course['term']}/{course['code'].replace(' ', '')}"
    return "/api/assets/" + "/".join(quote(p, safe="") for p in f"{prefix}/{rel}".split("/"))


# The second half of a compound extension. `data.tar.gz` should collide to
# `data-2.tar.gz`, not `data.tar-2.gz`: only the last extension would otherwise
# survive, which is also what the workspace uses to name the file's `kind`.
# Compound extensions are not formally enumerable, so this lists the wrappers
# that actually occur.
COMPOUND_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tar.bz", ".tar.Z")


def _split_extension(name: str) -> tuple[str, str]:
    """(`data`, `.tar.gz`) — the last extension, or the last compound one.

    `data.tar.gz` must collide to `data-2.tar.gz`, not `data.tar-2.gz`: only
    the last extension would otherwise survive, which is also what the
    workspace derives a file's `kind` from.
    """
    lower = name.lower()
    compound = next((e for e in COMPOUND_EXTENSIONS if lower.endswith(e) and len(name) > len(e)), None)
    if compound:
        return name[: -len(compound)], compound
    if "." in name[1:]:  # a leading dot is not an extension
        stem, ext = name.rsplit(".", 1)
        return stem, f".{ext}"
    return name, ""


def _unique_name_in(directory: Path, name: str) -> str:
    """`report.pdf`, or `report-2.pdf` when that name is already in `directory`.

    Takes a directory rather than assuming `uploads/`: the workspace Upload
    button can land in notes/ or work/ as well.
    """
    if not directory.is_dir():
        # Fresh directory — the first upload needs no suffix.
        return name
    stem, suffix = _split_extension(name)
    candidate = name
    n = 1
    while (directory / candidate).exists():
        n += 1
        candidate = f"{stem}-{n}{suffix}"
    return candidate


def unique_upload_name(course: dict, name: str) -> str:
    """`report.pdf`, or `report-2.pdf` when that name is already taken.

    Chat uploads used to be stored as `<uuid>-<name>` while the workspace
    Upload button stored the plain name — one feature, two naming conventions,
    and an `uploads/` full of names nobody can read. Suffixing only on a
    collision keeps the path the agent cites (`extract_file(path=...)`)
    human-readable without ever silently overwriting a file the user put there.
    """
    if not course.get("term") or not course.get("code"):
        # Unknown course: nothing to collide with, and workspace_upload is what
        # rejects that properly (400).
        return name
    return _unique_name_in(course_dir(course) / "uploads", name)


def _writable_rel(rel: str) -> bool:
    return rel.split("/", 1)[0] in WRITABLE_WORKSPACE_DIRS


def _resolve_workspace(course: dict, rel: str) -> Path:
    root = course_dir(course).resolve()
    full = (root / rel).resolve()
    if not full.is_relative_to(root):
        raise ValueError("path escapes the course dir")
    return full


def workspace_tree(course_id: int) -> dict | None:
    course = get_course(course_id)
    if not course:
        return None
    root = course_dir(course)
    if not root.exists():
        return {"root": root.name, "nodes": []}

    def walk(d: Path, rel: str, depth: int) -> list[dict]:
        if depth > 5:
            return []
        out = []
        for p in sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if p.name.startswith(".") or p.name.endswith(".prev") or p.name == "_assets":
                continue
            r = f"{rel}/{p.name}" if rel else p.name
            if p.is_dir():
                children = walk(p, r, depth + 1)
                out.append({"name": p.name, "path": r, "type": "dir",
                            "writable": p.name in WRITABLE_WORKSPACE_DIRS,
                            "children": children})
            else:
                try:
                    st = p.stat()
                    out.append({"name": p.name, "path": r, "type": "file",
                                "size": st.st_size,
                                "mtime": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                                "kind": p.suffix.lower().lstrip(".") or "file",
                                "writable": _writable_rel(r)})
                except OSError:
                    continue
        return out

    return {"root": root.name, "nodes": walk(root, "", 0)}


def workspace_read(course_id: int, rel: str) -> dict:
    course = get_course(course_id) or {"term": "", "code": ""}
    if not course.get("term"):
        raise ValueError("course not found")
    full = _resolve_workspace(course, rel)
    if not full.exists() or not full.is_file():
        raise FileNotFoundError(rel)
    # `asset` is returned for EVERY file, not just binaries: the workspace
    # Download control needs it for text files too, and the client cannot build
    # it — tree paths are course-relative while this URL is data-root-relative.
    asset = _asset_url(course, rel)
    if full.suffix.lower() in WORKSPACE_TEXT_SUFFIXES:
        if full.stat().st_size > WORKSPACE_READ_CAP:
            raise ValueError("file too large to edit — open in viewer")
        return {"text": full.read_text(encoding="utf-8", errors="replace"),
                "viewable": True, "asset": asset}
    return {"text": None, "viewable": False, "asset": asset}


def workspace_write(course_id: int, rel: str, content: str) -> dict:
    course = get_course(course_id) or {}
    if not course.get("term"):
        raise ValueError("course not found")
    if not _writable_rel(rel):
        raise PermissionError(READONLY_WORKSPACE_MSG)
    if len(content) > WORKSPACE_WRITE_CAP:
        raise ValueError("file too large to save")
    full = _resolve_workspace(course, rel)
    before = hashlib.sha256(full.read_bytes()).hexdigest() if full.exists() else None
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8")
    after = hashlib.sha256(full.read_bytes()).hexdigest()
    return {"path": rel, "size": full.stat().st_size, "before": before, "after": after}


def workspace_delete(course_id: int, rel: str) -> dict:
    course = get_course(course_id) or {}
    if not course.get("term"):
        raise ValueError("course not found")
    if not _writable_rel(rel):
        raise PermissionError(READONLY_WORKSPACE_MSG)
    full = _resolve_workspace(course, rel)
    if not full.exists() or not full.is_file():
        raise FileNotFoundError(rel)
    size = full.stat().st_size
    full.unlink()
    return {"path": rel, "size": size}


def workspace_mkdir(course_id: int, rel: str) -> dict:
    course = get_course(course_id) or {}
    if not course.get("term"):
        raise ValueError("course not found")
    if not _writable_rel(rel):
        raise PermissionError(READONLY_WORKSPACE_MSG)
    full = _resolve_workspace(course, rel)
    if full.exists():
        raise ValueError("already exists")
    full.mkdir(parents=True, exist_ok=True)
    return {"path": rel}


def workspace_upload(course_id: int, rel: str, reader) -> dict:
    """Stream raw bytes into a writable workspace file.

    `reader(remaining: int) -> bytes` is called until it returns empty bytes.
    Bytes go to a `.part` file and are atomically replaced on success, so a
    failed upload never leaves a truncated file. Raises PermissionError
    (non-writable dir), ValueError (traversal / oversize), or OSError(ENOSPC)
    (disk floor). No extraction — callers store bytes only."""
    course = get_course(course_id) or {}
    if not course.get("term"):
        raise ValueError("course not found")
    if not _writable_rel(rel):
        raise PermissionError(READONLY_WORKSPACE_MSG)
    full = _resolve_workspace(course, rel)
    if full.exists():
        # A repeat upload must not replace a file the user already put here: a
        # second `test.txt` becomes `test-2.txt`. The chat attachment path has
        # always versioned; the workspace Upload button did not, so its repeat
        # silently destroyed the earlier file.
        full = full.with_name(_unique_name_in(full.parent, full.name))
        rel = full.relative_to(course_dir(course).resolve()).as_posix()
    full.parent.mkdir(parents=True, exist_ok=True)
    tmp = full.with_name(full.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = reader(UPLOAD_MAX_BYTES - size)
                if not chunk:
                    break
                size += len(chunk)
                if size > UPLOAD_MAX_BYTES:
                    raise ValueError("file too large")
                if shutil.disk_usage(full.parent).free - len(chunk) < UPLOAD_MIN_FREE_BYTES:
                    raise OSError(errno.ENOSPC, "not enough disk space")
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, full)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return {"path": rel, "size": size, "sha256": digest.hexdigest()}


def workspace_audit(action: str, course_id: int, rel: str, detail: dict) -> None:
    from api.db import get_conn
    try:
        with get_conn() as c:
            c.execute(
                "INSERT INTO audit_log (actor, entity, entity_id, action, detail) VALUES (?,?,?,?,?)",
                ("user", "files", course_id, action, json.dumps(detail)))
            c.commit()
    except Exception:
        pass


def get_assignment(course_id: int, assignment_id: int) -> dict | None:
    r = _row("SELECT * FROM assignments WHERE course_id=? AND id=?", (course_id, assignment_id))
    if not r:
        return None
    out = _parse_assignment(r)
    out["grade"] = _assignment_grade(r)
    # The LMS stops serving submissions once a course closes (403 "past-semester
    # course"), and an older build let that 403 overwrite the mirror. The FILES
    # are still on disk and in the corpus, so show what is actually there instead
    # of an assignment that looks never submitted.
    if not out.get("submissions"):
        out["submissions"] = _submission_files_on_disk(r) or None
    return out


def _submission_files_on_disk(assignment: dict) -> list[dict]:
    """Submission files already downloaded for this folder, grouped by submitter.

    Derived from the corpus rather than the LMS, so it survives term close. Kept
    deliberately minimal: it can say which files exist, not when they were handed
    in or how they were marked.
    """
    from sync.sync import _safe_name

    course = _row("SELECT term, code FROM courses WHERE id=?", (assignment["course_id"],))
    title = assignment.get("title") or ""
    if not course or not title:
        return []
    prefix = (f"{course['term']}/{course['code'].replace(' ', '')}/Assignments/"
              f"{_safe_name(title)}/Submissions/")
    rows = _rows(
        "SELECT path, size FROM files WHERE course_id=? AND path LIKE ? ORDER BY path",
        (assignment["course_id"], prefix + "%"))
    by_person: dict[str, list[dict]] = {}
    for row in rows:
        rel = row["path"][len(prefix):]
        if "/" not in rel:
            continue
        person, name = rel.split("/", 1)
        if name.endswith(".md"):
            continue                       # extracted sibling of a PDF
        by_person.setdefault(person, []).append({
            "FileName": name,
            "Size": row["size"],
            "local": row["path"],
            "submitted_by": person,
        })
    if not by_person:
        return []
    group = assignment.get("group_category") is not None
    return [{
        "entity": person,
        "entity_kind": "group" if group else "user",
        "status_label": "on disk",
        "derived": True,
        "files": files,
    } for person, files in sorted(by_person.items())]


def _assignment_grade(assignment: dict) -> dict | None:
    """Score for one assignment, via the folder's own GradeItemId.

    Joined, never title-matched: the LMS folder names its grade item, and one
    course has three assignments whose titles only differ by punctuation. A
    NULL linkage means the assignment simply has no grade — not that we should
    guess which row it is.
    """
    gid = assignment.get("brightspace_grade_item_id")
    if not gid:
        return None
    r = _row(
        "SELECT v.points_numerator, v.points_denominator, v.weighted_numerator,"
        " v.weighted_denominator, v.displayed_grade, v.comments"
        " FROM grade_items i LEFT JOIN grade_values v ON v.grade_item_id = i.id"
        " WHERE i.course_id=? AND i.brightspace_grade_object_id=?",
        (assignment["course_id"], gid))
    if not r or r["points_numerator"] is None:
        return None
    # same two-decimal clip as the gradebook rows: the LMS leaves a repeating
    # tail when a category is split evenly (98.3333333333 / 100)
    num, den = round(r["points_numerator"], 2), r["points_denominator"]
    den = round(den, 2) if den is not None else None
    pct = (100.0 * num / den) if den else None
    return {"earned": num, "out_of": den,
            "pct": round(pct, 2) if pct is not None else None,
            "displayed_grade": r["displayed_grade"],
            "comments": r["comments"]}


def list_announcements(course_id: int | None = None, limit: int = 20) -> list[dict]:
    q = """SELECT a.*, c.code AS course_code FROM announcements a
           JOIN courses c ON c.id = a.course_id"""
    args: tuple = ()
    if course_id is not None:
        q += " WHERE a.course_id=?"
        args = (course_id,)
    q += " ORDER BY a.posted_at DESC LIMIT ?"
    return _rows(q, args + (limit,))


# ── events (assignments + exams + hand-created, next N days) ────────────
def _events_sql(base: str, course_id: int | None, args: tuple) -> tuple[str, tuple]:
    if course_id is not None:
        return base + " WHERE (? IS NULL OR a.course_id=?)", args + (course_id, course_id)
    return base, args


def events_next_days(days: int, course_id: int | None = None) -> list[dict]:
    from sync.config import Config as _SyncConfig

    _cfg = _SyncConfig.load()
    now = _now_iso()
    later = (now_local(_cfg) + datetime.timedelta(days=days)).astimezone(
        datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # source + brightspace_folder_id ride along so _dedupe_deadlines can prefer
    # a real dropbox folder over a mined sentence. Without them every row looked
    # equally authoritative and the winner was decided by string ordering.
    q = """SELECT a.id, a.course_id, c.code AS course_code, 'assignment' AS kind,
                  a.title, a.due_at AS starts_at, NULL AS ends_at, NULL AS notes,
                  a.source AS source, a.brightspace_folder_id AS brightspace_folder_id
           FROM assignments a JOIN courses c ON c.id=a.course_id
           WHERE a.due_at BETWEEN ? AND ? AND (? IS NULL OR a.course_id=?)
           UNION ALL
           SELECT e.id, e.course_id, c.code, 'exam', e.title, e.starts_at, NULL, NULL,
                  'brightspace', NULL
           FROM exams e JOIN courses c ON c.id=e.course_id
           WHERE e.starts_at BETWEEN ? AND ? AND (? IS NULL OR e.course_id=?)
           UNION ALL
           SELECT ev.id, ev.course_id, c.code, ev.kind, ev.title, ev.starts_at, ev.ends_at, ev.notes,
                  'event', NULL
           FROM events ev LEFT JOIN courses c ON c.id=ev.course_id
           WHERE ev.starts_at BETWEEN ? AND ? AND (? IS NULL OR ev.course_id=?)
           ORDER BY starts_at"""
    # Compare the DATE PREFIX, not the full mixed-format string. SQLite's
    # datetime('now') writes `YYYY-MM-DD HH:MM:SS` while D2L ISO values use
    # `YYYY-MM-DDTHH:MM...Z`; 'T' (0x54) sorts after space (0x20), so a
    # space-separated bound excluded ISO events on the boundary day and a
    # `Z`-suffixed value could sort outside entirely. substr(...,1,10) gives a
    # consistent YYYY-MM-DD shape for all three stored forms.
    q = q.replace("a.due_at BETWEEN ? AND ?", "substr(a.due_at,1,10) BETWEEN ? AND ?")
    q = q.replace("e.starts_at BETWEEN ? AND ?", "substr(e.starts_at,1,10) BETWEEN ? AND ?")
    q = q.replace("ev.starts_at BETWEEN ? AND ?", "substr(ev.starts_at,1,10) BETWEEN ? AND ?")
    now_day = now[:10]
    later_day = later[:10]

    def bound(value: str) -> str:
        return value[:10] if isinstance(value, str) else value

    args = tuple(bound(x) for x in (now_day, later_day, course_id, course_id) * 3)
    rows = _dedupe_deadlines(_rows(q, args))
    # Keep `starts_at` verbatim for callers that need the raw harness value, but
    # also give them a ready-to-display local time + zone. The API used to hand
    # out a mix of `...Z`, date-only and naive strings with no hint, and the UI
    # (and the agent) each guessed a different conversion.
    for r in rows:
        if r.get("starts_at"):
            r["starts_at_local"] = fmt_local(r["starts_at"], _cfg)
            r["timezone"] = tz_name(_cfg)
    return rows


def list_events(course_id: int | None = None,
                from_dt: str | None = None, to_dt: str | None = None) -> list[dict]:
    q = """SELECT ev.id, ev.course_id, c.code AS course_code, ev.kind, ev.title,
                  ev.starts_at, ev.ends_at, ev.notes
           FROM events ev LEFT JOIN courses c ON c.id=ev.course_id WHERE 1=1"""
    args: tuple = ()
    if course_id is not None:
        q += " AND ev.course_id=?"
        args += (course_id,)
    if from_dt:
        q += " AND ev.starts_at >= ?"
        args += (from_dt,)
    if to_dt:
        q += " AND ev.starts_at <= ?"
        args += (to_dt,)
    q += " ORDER BY ev.starts_at"
    return _rows(q, args)


# ── memory card ─────────────────────────────────────────────────────────
def get_memory_card(course_id: int) -> str:
    course = get_course(course_id)
    if not course:
        return ""
    p = SCHOOL_ROOT / course["term"] / course["code"].replace(" ", "") / "memory-card.md"
    if p.exists():
        # No silent truncation here. The card is bounded upstream by
        # agent.memory.MAX_CARD_TOKENS (~24k chars worst case) and reports its own
        # overflow in a footer, so this is only a guard against a pathological
        # file — set well above what the generator can produce.
        return p.read_text()[:200_000]
    return ""


# ── sync runs / digest ──────────────────────────────────────────────────
def latest_sync_status() -> dict:
    last = _row("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1")
    token_valid = False
    try:
        from sync.token_store import TokenStore
        store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)
        token_valid = bool(store.load())
    except Exception:
        pass

    auto_sync = {"enabled": False, "time": "", "catch_up": True,
                 "timezone": "local", "last_attempt_date": None}
    try:
        from api.scheduler import read_state, state_path
        from sync.config import Config as SyncConfig

        sched_cfg = SyncConfig.load()
        state = read_state(state_path(sched_cfg))
        auto_sync = {
            "enabled": sched_cfg.auto_sync_enabled,
            "time": sched_cfg.auto_sync_time,
            "catch_up": sched_cfg.auto_sync_catch_up,
            "timezone": sched_cfg.timezone or "local",
            "last_attempt_date": state.last_date,
            # Attempted is not succeeded: a failed slot retries, so the UI can
            # show "today's sync has not succeeded yet" instead of implying the
            # day is done because a run was launched.
            "last_success_date": state.last_success_date,
            "attempts": state.attempts,
            "last_attempt_at": state.last_attempt_at,
        }
    except Exception:
        pass
    return {"status": (last or {}).get("status", "never"), "last_run": last,
            "token_valid": token_valid, "auto_sync": auto_sync}


def list_sync_runs(limit: int = 20) -> list[dict]:
    return _rows("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,))


def get_sync_run(run_id: int) -> dict | None:
    return _row("SELECT * FROM sync_runs WHERE id=?", (run_id,))


def get_sync_log(run_id: int) -> str:
    run = get_sync_run(run_id)
    if not run:
        return ""
    # While the run is in flight the final markdown log does not exist yet;
    # serve the live progress stream instead so the UI is never blank.
    if run.get("status") == "running":
        live = _find_live_log(run_id)
        if live is not None:
            try:
                return live.read_text()[-20_000:]
            except OSError:
                pass
    if not run.get("log_path"):
        # Finished but no final log (e.g. an early failure): fall back to the
        # live stream if one was captured.
        live = _find_live_log(run_id)
        if live is not None:
            try:
                return live.read_text()[-20_000:]
            except OSError:
                pass
        return ""
    p = Path(run["log_path"])
    if p.exists():
        return p.read_text()[:20_000]
    return ""


def _find_live_log(run_id: int) -> Path | None:
    """Newest live log file for a run id (date dirs, retry-safe)."""
    live_root = SCHOOL_ROOT / "sync_logs" / "live"
    if not live_root.exists():
        return None
    candidates = sorted(live_root.glob(f"*/{run_id}.log"))
    return candidates[-1] if candidates else None


def get_digest() -> dict:
    logs_dir = SCHOOL_ROOT / "sync_logs"
    current = logs_dir / "digest.md"
    if current.exists():
        meta_path = logs_dir / "digest.meta.json"
        try:
            meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        except (OSError, ValueError):
            meta = {}
        return {
            "generated_at": str(meta.get("generated_at") or ""),
            "markdown": current.read_text()[:20_000],
            "source": str(current),
            "generated_by": meta.get("generated_by") or "deterministic",
        }
    logs = sorted(logs_dir.glob("*.md")) if logs_dir.exists() else []
    if not logs:
        return {"generated_at": "", "markdown": "", "source": "",
                "generated_by": "legacy"}
    legacy = logs[-1]
    return {"generated_at": legacy.stem, "markdown": legacy.read_text()[:20_000],
            "source": str(legacy), "generated_by": "legacy"}


# ── sync trigger (background) ───────────────────────────────────────────
# Guarded because each call spawns a daemon thread: without this, N clicks (or
# a scripted loop) start N SyncEngines against the same SQLite file, racing on
# a 5s busy timeout and duplicating API/LLM work. The lock makes check-and-set
# atomic, which the bare flag was not (these run in FastAPI's threadpool).
_sync_lock = threading.Lock()
_sync_in_progress = False


class _LiveLogTee(io.TextIOBase):
    """Mirror the sync engine's stdout into a per-run live log file.

    The engine reports progress with plain print() lines; before this they
    only reached docker logs, so the UI showed an empty log until the run
    finished. Every complete line is appended to the live file as it is
    printed, and still forwarded to the real stdout. Writes never raise into
    the sync: a log failure must not kill a run.
    """

    def __init__(self, original, path: Path):
        self._original = original
        self._path = path
        self._buf = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(path, "a", encoding="utf-8")
        except OSError:
            self._fh = None

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        try:
            self._original.write(s)
        except Exception:
            pass
        if self._fh is not None:
            try:
                self._buf += s
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    self._fh.write(line + "\n")
                self._fh.flush()
            except Exception:
                pass
        return len(s)

    def flush(self) -> None:
        try:
            self._original.flush()
        except Exception:
            pass
        if self._fh is not None:
            try:
                self._fh.flush()
            except Exception:
                pass

    def close(self) -> None:
        if self._fh is not None:
            try:
                if self._buf:
                    self._fh.write(self._buf)
                    self._buf = ""
                self._fh.close()
            except Exception:
                pass
            self._fh = None


def _live_log_path(run_id: int) -> Path:
    return (SCHOOL_ROOT / "sync_logs" / "live"
            / datetime.datetime.now().strftime("%Y-%m-%d") / f"{run_id}.log")


def trigger_sync(course_id: int | None = None, trigger: str = "manual") -> dict:
    global _sync_in_progress
    with _sync_lock:
        if _sync_in_progress:
            return {"run_id": 0, "status": "in_progress",
                    "message": "Sync already running"}
        _sync_in_progress = True

    def _run() -> None:
        global _sync_in_progress
        db = None
        client = None
        tee = None
        try:
            from sync.d2l import D2LClient, D2LAuthError
            from sync.sync import SyncEngine
            from sync.token_store import TokenStore
            from sync.db import DB
            from sync.config import Config as SyncCfg
            cfg = SyncCfg.load()
            store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)

            def _do_auth():
                from sync.auth import auth as _auth
                _auth(cfg, store)

            db = DB(cfg.db_path)
            # Reserve the run row up front so the live log has a stable id from
            # the first printed line; engine.run adopts it instead of inserting
            # a second row.
            run_id = db.start_sync(trigger)
            tee = _LiveLogTee(sys.stdout, _live_log_path(run_id))
            sys.stdout = tee
            print(f"[sync] run {run_id} started ({trigger})", flush=True)
            client = D2LClient(cfg.base_url, store.load, on_auth_error=_do_auth)
            engine = SyncEngine(cfg, db, client)
            code = None
            if course_id:
                row = db.conn.execute("SELECT code FROM courses WHERE id=?", (course_id,)).fetchone()
                code = row["code"] if row else None
            try:
                engine.run(code=code, trigger=trigger, run_id=run_id)
            except D2LAuthError:
                print("[sync] token expired mid-sync — auto-reauthenticating...", flush=True)
                from sync.auth import auth
                auth(cfg, store)
                # the retry builds a fresh client — close the old pool first or
                # its connections leak
                client.close()
                store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)
                client = D2LClient(cfg.base_url, store.load, on_auth_error=_do_auth)
                engine = SyncEngine(cfg, db, client)
                # Fresh row for the retry: the first attempt's row stays as the
                # auth-failure record, and the live log keeps appending under
                # the original id so the UI sees one continuous stream.
                retry_id = db.start_sync(trigger)
                print(f"[sync] retrying as run {retry_id}", flush=True)
                try:
                    engine.run(code=code, trigger=trigger, run_id=retry_id)
                except Exception as retry_err:
                    # If re-auth or the retry itself fails, record a failed row
                    # instead of leaving only a log line — the UI reads the row.
                    db.finish_sync(retry_id, "failed", error=f"after auto-reauth: {retry_err}")
                    raise
        except Exception:
            # This used to be a bare `pass` while the route still answered
            # {"status": "started"}, so the UI showed a sync that had already
            # died. Log it; the sync_runs row carries the failure detail.
            logging.exception("[sync] background sync failed")
        finally:
            # Release the httpx pool and the SQLite connection on every path.
            # The old code skipped both whenever engine.run() raised anything
            # other than D2LAuthError.
            if tee is not None:
                sys.stdout = tee._original
                tee.close()
            if client is not None:
                client.close()
            if db is not None:
                db.close()
            _sync_in_progress = False

    threading.Thread(target=_run, daemon=True).start()
    return {"run_id": 0, "status": "started", "message": "sync running in background"}


def sync_in_progress() -> bool:
    """Whether a background sync holds the engine. Public accessor so other
    modules don't reach into the private flag."""
    return _sync_in_progress


def search_index_summary(cfg) -> dict:
    """Chunk count + which embed_model built the vectors.

    `chunk_meta` is created by sync.search.rebuild, so on a never-indexed DB
    the SELECTs raise OperationalError — that means "no index", not an error.

    Plain sqlite3, not sync.db.DB: DB.__init__ runs schema migrations, so a
    GET would mutate the DB as a side effect, and when _migrate() raises on an
    unseeded DB its connection is never closed — one leak per settings read.
    """
    chunks = 0
    stored: str | None = None
    conn = None
    try:
        conn = sqlite3.connect(str(cfg.db_path))
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        row = conn.execute("SELECT v FROM chunk_meta WHERE k='embed_model'").fetchone()
        stored = row[0] if row else None
    except sqlite3.OperationalError:
        pass
    except Exception:
        logging.exception("[settings] could not read the search index summary")
    finally:
        if conn is not None:
            conn.close()
    want = cfg.embed_model or None
    # "none" is what rebuild writes in lexical mode.
    stored_model = None if stored in (None, "none") else stored
    return {"chunks": chunks, "embed_model": stored_model,
            "stale": stored_model != want}


def search_corpus(q: str, course_id: int | None = None,
                  top_k: int = 8) -> dict:
    """Ranked corpus search over the indexed chunks.

    The agent reaches the same ranker through its ``search_corpus`` tool; this
    is the HTTP surface for everything that is not a model call: the demo (no
    endpoint configured), scripts, and citation links. Read-only.
    """
    from sync.search import search as _search

    class _View:
        """sync.search only touches ``.conn``; this keeps the request on the
        pooled connection from get_conn() instead of opening a second one."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

    with get_conn() as conn:
        hits = _search(cfg, _View(conn), q, course_id=course_id, top_k=top_k)
    return {"query": q, "hits": hits}


# ── auth ────────────────────────────────────────────────────────────────────
_auth_lock = threading.Lock()
_auth_in_progress = False


def trigger_auth() -> dict:
    global _auth_in_progress
    # Atomic check-and-set: the bare flag raced in the threadpool, so two
    # concurrent POSTs could both start a login (two Duo pushes).
    with _auth_lock:
        if _auth_in_progress:
            return {"status": "in_progress", "message": "Auth already running — approve Duo push"}
        _auth_in_progress = True

    def _run() -> None:
        global _auth_in_progress
        try:
            from sync.config import Config as HarnessConfig
            from sync.token_store import TokenStore
            from sync.auth import auth as do_auth
            cfg = HarnessConfig.load()
            store = TokenStore(cfg.token_dir, ttl=cfg.token_ttl, refresh_buffer=cfg.refresh_buffer)
            do_auth(cfg, store)
        except Exception:
            pass
        finally:
            _auth_in_progress = False

    threading.Thread(target=_run, daemon=True).start()
    return {"status": "started", "message": "Auth started — approve Duo push on your device"}


def auth_status() -> dict:
    return {"in_progress": _auth_in_progress}
