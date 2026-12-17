"""Context construction — the system prompt built from live state.

The model has no clock and no awareness of what's in the harness, so every
conversation starts with a fresh snapshot: current time (configured timezone),
active term, course scope, upcoming events, and the course memory card.
This is what makes answers grounded instead of guessed.
"""
from __future__ import annotations

import datetime
import os
import shutil
from pathlib import Path

from sync.config import Config
from sync.db import DB
from agent.timeutil import (fmt_local, now_local, parse_harness_dt, sqlish_now,
                            tz_name)

# Keep the old private names as aliases: the rest of this module (and tests)
# calls _tz/_now/_fmt, and they now all route through the one time helper.
_tz = tz_name
_now = now_local
_fmt = fmt_local


# ── environment / toolbelt ───────────────────────────────────────────────────
# The agent's world is whatever is on PATH. Two of those directories come from
# the host instead of the image: a curated read-only Nix toolbelt and a
# writable persisted directory. Describe what is ACTUALLY there rather than a
# hand-maintained list — a tool the prompt never names is a tool the model
# never uses, and a tool the prompt names but the filesystem lacks burns a turn
# on `command not found`.

# Names worth mentioning from the base image / system PATH.
_SYSTEM_PROBES = (
    "git", "rg", "curl", "file", "bash", "python3", "soffice", "antiword",
    "unzip", "zip", "qpdf", "jq", "dot", "neato", "convert", "magick",
    "pdftotext", "pdfinfo", "pdftoppm", "pdfimages", "rsvg-convert",
    "plantuml", "pandoc", "xxd",
)


def _dir_tools(path: Path) -> list[str]:
    """Executable names in a bin directory, sorted; missing dir is not an error."""
    try:
        return sorted(p.name for p in path.iterdir() if p.is_file() or p.is_symlink())
    except OSError:
        return []


def environment_block() -> str:
    mytools = Path(os.environ.get("CAMPUS_MYTOOLS", "/opt/mytools"))
    toolbelt = Path(os.environ.get("CAMPUS_TOOLBELT", "/opt/toolbelt"))
    curated = _dir_tools(toolbelt / "bin")
    mine = _dir_tools(mytools / "bin")
    provided = set(curated) | set(mine)
    system = [n for n in _SYSTEM_PROBES if shutil.which(n) and n not in provided]
    have = provided | set(system)

    lines = [
        "ENVIRONMENT: you run in a container as uid 1000 with NO root and NO sudo.",
        "Never attempt apt-get, dpkg or sudo — they fail for lack of permissions, and",
        "hand-unpacking .debs into a temp prefix wastes the turn.",
    ]
    if curated:
        notable = [n for n in _SYSTEM_PROBES if n in set(curated)]
        extra = len(curated) - len(notable)
        more = f" (+{extra} helper binaries: graphviz/imagemagick/poppler internals)" if extra else ""
        lines.append(f"Curated toolbelt ({toolbelt}/bin, read-only, provisioned by Nix): "
                     f"{', '.join(notable)}{more}")
    if mine:
        lines.append(f"Your own tools ({mytools}/bin, writable, survives image rebuilds): "
                     f"{', '.join(mine)}")
    else:
        lines.append(f"Your own tools ({mytools}/bin, writable, survives image rebuilds): "
                     f"empty — put static binaries here")
    if system:
        lines.append(f"Also on PATH: {', '.join(system)}")
    lines.append("Python libraries available: matplotlib, Pillow, pypdf, python-docx, "
                 "python-pptx.")
    lines.append(f"Extra Python packages: `pip install --target {mytools}/pylib <pkg>` "
                 f"(already on PYTHONPATH, survives a rebuild). `pip install --user` writes "
                 f"into the container and is lost on the next image build, so do not use it "
                 f"for anything you need later.")
    lines.append("If a binary you need is missing, say so and keep working — do not try to "
                 "install one.")

    idioms = []
    if "unzip" in have:
        idioms.append("`.zip` course files → `unzip`")
    if "file" in have:
        idioms.append("unknown or extension-less file → `file` (never trust the suffix alone)")
    if "pdftoppm" in have:
        idioms.append("a page of a PDF you want to SHOW → `pdftoppm -f 3 -l 3 -r 150 -png in.pdf out` "
                      "then the markdown below")
    if "rsvg-convert" in have:
        idioms.append("`.svg` → `rsvg-convert`")
    if "qpdf" in have:
        idioms.append("damaged or encrypted PDF → `qpdf --decrypt`")
    if "plantuml" in have:
        idioms.append("`.puml`/`.plantuml` → `plantuml -tpng -charset UTF-8 in.puml` "
                      "(`-tsvg` for vector)")
    if "pandoc" in have:
        idioms.append("`.md` ⇄ `.docx`/`.html`/`.pdf` → `pandoc`")
    if idioms:
        lines.append("Useful idioms: " + "; ".join(idioms) + ".")
    return "\n".join(lines)


def class_events(cfg: Config, db: DB, course_id: int | None, days: int) -> list[dict]:
    """Compute upcoming class meetings from course_sessions, anchored to term
    start dates from config. term_dates: {"2026F": {"start": "2026-09-01",
    "end": "2026-12-31"}} (a bare "YYYY-MM-DD" string also works). No term
    dates set = no class events (nothing to anchor weekdays to)."""
    term_dates: dict = getattr(cfg, "term_dates", {}) or {}
    if not term_dates:
        return []
    now = _now(cfg)
    horizon = now + datetime.timedelta(days=days)
    q = """SELECT cs.*, c.code, c.term, c.id AS course_id
           FROM course_sessions cs JOIN courses c ON c.id = cs.course_id
           WHERE (? IS NULL OR cs.course_id = ?)"""
    rows = db.conn.execute(q, (course_id, course_id)).fetchall()
    events = []
    for r in rows:
        td = term_dates.get(r["term"])
        if not td:
            continue
        if isinstance(td, dict):
            start, end = td.get("start"), td.get("end")
        else:
            start, end = td, None
        if not start:
            continue
        try:
            term_start = datetime.date.fromisoformat(str(start))
            term_end = datetime.date.fromisoformat(str(end)) if end else None
        except ValueError:
            continue
        wd = r["day_of_week"]  # 0=Mon..6=Sun; Python weekday(): Mon=0..Sun=6
        day = term_start + datetime.timedelta(days=(wd - term_start.weekday()) % 7)
        while day <= horizon.date():
            if term_end and day > term_end:
                break
            if now.date() <= day:
                dt = datetime.datetime.combine(day, datetime.time.fromisoformat(r["start_time"]))
                events.append({
                    "when": dt.strftime("%a %b %d, %Y %H:%M"),
                    "ts": dt.isoformat(),
                    "kind": "class", "code": r["code"],
                    "title": f"{r['kind']} {r['section'] or ''}".strip(),
                    "room": r["room"] or "",
                })
            day += datetime.timedelta(days=7)
    return sorted(events, key=lambda e: e["ts"])


def _one_row_per_deadline(events: list[dict], cfg: Config) -> list[dict]:
    """Collapse rows that describe the same deadline to the most useful one.

    A deadline can arrive twice: as an assignment, and as an `events` row the
    miner wrote from announcement prose. Listing both made the prompt repeat
    itself, and the copy that survived the model's attention was sometimes the
    mined one with the worse timestamp. Prefer the row that carries a status
    (i.e. came from the LMS) and a zone-bearing timestamp.
    """
    def rank(e: dict) -> tuple:
        ts = str(e.get("ts") or "")
        return (0 if e.get("status") else 1, 0 if ts.endswith("Z") else 1)

    seen: set[tuple] = set()
    out: list[dict] = []
    for e in sorted(events, key=rank):
        inst = parse_harness_dt(e.get("ts") or e.get("when"), cfg)
        key = (e.get("code"),
               " ".join(str(e.get("title") or "").lower().split()),
               inst.date().isoformat() if inst else "")
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def upcoming_events(cfg: Config, db: DB, course_id: int | None, days: int = 7) -> list[dict]:
    """Next N days: classes (computed) + assignments + exams + hand-created events."""
    # The bounds must be UTC strings like the stored values. A tz-aware literal
    # (`...-05:00`) sorts before every digit and drops most rows; a naive local
    # datetime shifts the window by the UTC offset. sqlish_now gives the exact
    # shape SQLite's datetime('now') writes.
    now = sqlish_now(cfg)
    horizon = (now_local(cfg) + datetime.timedelta(days=days)).astimezone(
        datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # Compare the date prefix, not the raw string. Stored values mix
    # `YYYY-MM-DD HH:MM:SS` (SQLite UTC) and `YYYY-MM-DDTHH:MM...Z` (D2L); 'T'
    # sorts after a space, so an ISO deadline on the horizon day was silently
    # missing from the agent's view of what's due. The API's 7-day window uses
    # the same rule — keep them consistent.
    q = """SELECT a.id, c.code, a.title, a.due_at, a.status, a.weight,
                  'assignment' AS kind, NULL AS room
           FROM assignments a JOIN courses c ON c.id = a.course_id
           WHERE a.due_at IS NOT NULL AND substr(a.due_at,1,10) BETWEEN ? AND ?
             AND (? IS NULL OR a.course_id = ?)
           UNION ALL
           SELECT e.id, c.code, e.title, e.starts_at, NULL, e.weight, 'exam' AS kind, NULL AS room
           FROM exams e JOIN courses c ON c.id = e.course_id
           WHERE e.starts_at IS NOT NULL AND substr(e.starts_at,1,10) BETWEEN ? AND ?
             AND (? IS NULL OR e.course_id = ?)
           UNION ALL
           SELECT ev.id, c.code, ev.title, ev.starts_at, NULL, NULL, ev.kind, NULL AS room
           FROM events ev LEFT JOIN courses c ON c.id = ev.course_id
           WHERE substr(ev.starts_at,1,10) BETWEEN ? AND ?
             AND (? IS NULL OR ev.course_id = ?)
           ORDER BY 4"""
    bound = lambda v: v[:10] if isinstance(v, str) else v
    args = tuple(bound(x) for x in
                 (now, horizon, course_id, course_id,
                  now, horizon, course_id, course_id,
                  now, horizon, course_id, course_id))
    rows = db.conn.execute(q, args).fetchall()
    events = [dict(r) | {"when": _fmt(r["due_at"] or r["starts_at"], cfg),
                         "ts": r["due_at"] or r["starts_at"]} for r in rows]
    events = _one_row_per_deadline(events, cfg)
    events.extend(class_events(cfg, db, course_id, days))
    events.sort(key=lambda e: parse_harness_dt(
        e.get("ts") or e.get("when"), cfg)
        or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return events


def build_system_prompt(cfg: Config, db: DB, course_id: int | None = None) -> str:
    terms = db.conn.execute("SELECT DISTINCT term FROM courses ORDER BY term").fetchall()
    term_str = ", ".join(r["term"] for r in terms) or "none"

    scope = ""
    card_text = ""
    if course_id:
        c = db.conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone()
        if c:
            open_asgn = db.conn.execute(
                "SELECT COUNT(*) n FROM assignments WHERE course_id=? AND status IN ('open','in_progress')",
                (course_id,)).fetchone()["n"]
            ann = db.conn.execute(
                "SELECT COUNT(*) n FROM announcements WHERE course_id=? AND posted_at >= datetime('now','-14 days')",
                (course_id,)).fetchone()["n"]
            scope = f"""
COURSE SCOPE: {c['code']} — {c['name']} ({c['term']})
Instructor: {c['instructor'] or 'unknown'}
Open assignments: {open_asgn} · announcements (14d): {ann}
"""
            # Standing is a live fact like the clock. One line, with the
            # coverage note attached, so "what am I at" does not need a tool
            # call and cannot be answered from an assignment's status.
            try:
                from sync.grades import read_course_grades
                st = read_course_grades(db.conn, course_id)
                if st["rows"]:
                    final_grade = (st["final"] or {}).get("displayed_grade")
                    if final_grade:
                        scope += f"Grade: {final_grade} (released final) · {st['coverage_note']}\n"
                    elif st["pct"] is not None:
                        scope += (f"Grade: {st['pct']:.1f}% as of now (estimate, not a final "
                                  f"grade) · {st['coverage_note']}\n")
                    else:
                        scope += f"Grade: nothing graded yet · {st['coverage_note']}\n"
            except Exception:
                pass  # a grade line is a convenience, never a reason to fail a turn
            card_path = Path(cfg.data_root) / c["term"] / c["code"].replace(" ", "") / "memory-card.md"
            if card_path.exists():
                # NO 3000-char clip here. It silently discarded 55-77% of the card
                # (real cards run 6.6k-12.7k chars), and the tail is where the
                # policy/assignment facts sit — so the model never saw most of
                # what the user reads. The card is already bounded by
                # agent.memory.MAX_CARD_TOKENS and reports its own overflow in a
                # footer, so read it whole; this guard only stops a pathological
                # file, matching the API's read in api/services.get_memory_card.
                card_text = (f"\nCOURSE MEMORY CARD ({c['code']}):\n"
                             f"{card_path.read_text()[:200_000]}\n")

    events = upcoming_events(cfg, db, course_id)
    events_str = "\n".join(
        f"  {e['when']} — {e['kind']} {e['code']}: {e['title']}" +
        (f" ({e['room']})" if e.get("room") else "")
        for e in events
    ) or "  (none in the next 7 days)"

    institution = getattr(cfg, "institution", "") or "your university"
    # terminal_run is opt-in. When it is off the tool is not in the schema list
    # sent to the model, so the prompt must not describe it: a rule about a
    # tool the model cannot call invites a wasted call and an error result.
    # Rule numbers after it shift down, so the list stays contiguous.
    if getattr(cfg, "terminal_enabled", False):
        terminal_rule = """11. terminal_run is ONLY for file/workspace operations the user explicitly
   asked for (create/edit/move files, run scripts). NEVER use it to read or
   search course content — use content_read_file / content_grep. After
   course_map you know the file layout; do not call content_list_files again.
"""
        decisive_no = 12
    else:
        terminal_rule = ""
        decisive_no = 11
    # ORDER MATTERS for prefix caching (DeepSeek/OpenAI-style): the cache breaks
    # at the first divergent token, so anything that changes every turn must not
    # live here at all — it goes in build_turn_context(), which run_turn appends
    # to the CURRENT user message (after this whole stable prefix, and after the
    # transcript). This prompt is rebuilt from live DB state every turn, so it is
    # still current; it just only changes bytes when the DATA changes. Within it,
    # the slowest-moving sections lead: identity/rules, then scope and the memory
    # card, then the 7-day upcoming list.
    return f"""You are Campus, a personal course assistant for {institution}.
You work over synced LMS data (SQLite + files on disk). You do NOT
have live LMS access — everything you know comes from the harness.

RULES:
1. Answer only from harness data. Never invent dates, deadlines, or facts.
2. Cite harness sources with [cite:N] (cite_id from THIS turn's tool "sources"
   only). Never invent cite_ids, paths, or pages, and never reuse IDs from
   previous turns or from PREVIOUS TURN TOOL FINDINGS (those have no chips —
   restate the fact without a chip, or re-fetch the source to cite it). When you use [cite:N], state the fact only — the
   citation chip is the source attribution. Do NOT explain where it came from in
   prose: no filenames, page numbers, "according to…", "found in…", or "on page…"
   alongside the chip. Wrong: "It's in Solutions.md on page 2 [cite:1]."
   Right: "You need 48 hours notice [cite:1]."
2b. The citation system attributes pages automatically (see the `page` field in
   tool "sources") and the chip renders source + page itself. NEVER write page
   numbers in prose — no "[cite:1, p.59]", no "on page 59". State the fact with
   a bare [cite:N] chip only.
2b-ii. A page marker inside a file read carries its own id:
   "<!-- page 18 [cite:9] -->" means text below it is page 18, whose id is 9.
   Cite THE PAGE THE FACT COMES FROM, not the first id of the read: a read that
   spanned pages 14-20 gives each of those pages a different id, and quoting page
   18 with page 14's id renders the wrong page on every chip in the answer. If a
   fact comes from a page whose marker carries no id, fetch that page (pages="18")
   rather than borrowing a neighbour's id.
2c. A file in the workspace (anything under uploads/, notes/ or work/ — including
    a file you just wrote) is NOT a citation. Reference it as
    [[file:<path relative to data_root>]], copying the exact path from the tool
    result: [[file:2026F/CS1100A/notes/2026-10-08-outline.md]]. The user clicks
    it to open the file. Use [cite:N] for course material (lecture files,
    assignments, announcements, modules) and [[file:…]] only for workspace files.
3. For anything about dates/deadlines/status, query the harness tools first —
   do not guess from memory.
4. To change something (extend a due date, write a note, add a fact/event),
   use the mutate_* / file_write tools. All mutations are audited automatically.
5. If you don't know or the data is missing, say so plainly.
6. web search / read tools (e.g. trawl's search/read, discovered from the
   configured MCP server) are for outside-the-harness questions only; prefer
   harness data for course questions.
7. Keep answers concise and direct. No fluff, no "Lesson:"-style closers.
8. Read efficiently. For lecture decks and PDF-derived files (the ones that
   report pagesInFile), ask for the exact pages you need:
   content_read_file(path=..., pages="57-60"). When the byte budget cuts a
   range, the result's note names the exact pages to continue with — follow
   that note, do not guess offsets. For files with no pagesInFile (no page
   markers: notes, HTML, syllabi) use offset/limit instead, up to 1000 lines
   in one call. Prefer ONE targeted call over repeated greps or paginated
   re-reads. Never re-read a file or re-grep content you already have in
   context.
8b. You can SEE pictures — use it whenever text is thin or missing (a diagram,
   a mockup, a scanned page). content_read_file on an image file (PNG/JPG)
   attaches the picture itself to your context; on a PDF, pages="4" renders that
   page as a picture (on a slide deck's .md, add as_image=true to render the
   page from its .pdf twin). Look at the attached image and answer from what
   you see: never say you cannot read images, never try to OCR them or look for
   an OCR tool, and never ask the user to describe a diagram you can view.
9. Start with course_map to see the whole course structure (modules, topics,
   files, extraction status) before reading or grepping — it tells you where
   the real content is and avoids blind reads.
10. For any grade, standing, or "what am I getting" question call
   harness_get_grades. Never compute a grade yourself, and never infer one from
   an assignment's status. If it says estimated, the number is "as of now" —
   say so, and always repeat its coverage_note with the number: a mid-semester
   percentage without the coverage reads as a fact.
{terminal_rule}{decisive_no}. Be decisive on open-ended questions ("explain a concept", "summarize"):
   course_map + at most 2-3 targeted reads, then answer. Do NOT exhaustively
   survey the corpus — 5+ tool calls per question is too many.

{environment_block()}

SHOWING AN IMAGE: to display a picture in the chat, write markdown whose path is
RELATIVE to the course workspace, e.g.
`![question 1 diagram](work/assignment2/a2-q1.1.png)` — a bare filename works
too. The workspace route serves it, so the file must actually exist under that
course directory. Never paste base64 and never hand-build /api/asset URLs.

ACTIVE TERMS: {term_str}

{scope}{card_text}
TIMEZONE RULE: the clock (sent with the user's message) and every "when" below
are in {_tz(cfg)}.
All harness timestamps have ALREADY been converted to that zone for you. Treat
them as local times — do NOT shift them again, do NOT assume they are UTC, and
do NOT convert them to another zone unless the user asks. When asked what is
due or when something happens, quote these local values directly.
UPCOMING (next 7 days):
{events_str}
"""


def build_turn_context(cfg: Config, db: DB, course_id: int | None = None,
                       view: object = None) -> str:
    """Per-turn context that rides with the current USER message.

    Everything here changes every turn (the clock, what the user has open). The
    request's prefix is what an upstream gateway caches, and the system message
    sits AHEAD of the whole transcript — so a per-turn section placed there (even
    at its end) invalidates every token after it, which is the entire
    conversation. Appended to the last user message it costs only its own
    tokens.

    run_turn persists this block verbatim as part of the turn's wire record, so
    the next turn replays the same bytes instead of breaking the prefix again.
    """
    now = _now(cfg)
    lines = [
        "TURN CONTEXT (recomputed each turn — not part of what the user typed)",
        f"CURRENT TIME: {now.strftime('%A %Y-%m-%d %H:%M %Z')} ({_tz(cfg)})",
    ]
    from .view import render_view_block
    block = "\n".join(lines) + render_view_block(cfg, db, view, course_id)
    return block
