"""Autonomous sync mining — pure helpers shared by corpus builder, parser, applier.

Deterministic first: everything in this section is regex/hashing only, no LLM.
"""
from __future__ import annotations

import datetime
import hashlib
import re
from pathlib import Path

from sync.htmltext import anchors_to_text

OUTLINE_NAME_RE = re.compile(r"(outline|course\s*outline|syllabus)", re.I)
DATE_LINE_RE = re.compile(
    r"(\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}(/\d{2,4})?\b|"
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}\b|"
    r"\b(midterm|final|exam|quiz|lab|assignment|project|due|deadline|weight|worth|%)\b)",
    re.I)
_HARD_DATE_RE = re.compile(
    r"(\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}(/\d{2,4})?\b|"
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}\b)",
    re.I)
POLICY_LINE_RE = re.compile(
    r"\b(grading|weight|worth|%|policy|policies|plagiarism|accommodat|late|penalty|"
    r"office hours|instructor|professor|ta\b|textbook|prerequisite|attendance)\b",
    re.I)


def stable_uid(code: str, title: str, starts_at: str) -> str:
    """16-hex-char dedupe key: sha256(code|title|starts_at).

    Same input twice (re-sync) MUST yield the same key so INSERT OR IGNORE
    dedupes; different courses/titles/dates MUST differ."""
    h = hashlib.sha256(f"{code}|{title}|{starts_at}".encode("utf-8")).hexdigest()
    return h[:16]


def classify_file(rel: str) -> str:
    """outline | assignment | content | slides | other — from path alone, no I/O."""
    low = (rel or "").lower()
    if OUTLINE_NAME_RE.search(low):
        return "outline"
    if "dropbox" in low or "assignment" in low or "assignments" in low:
        return "assignment"
    if "/slides/" in low or low.endswith((".pptx", ".ppt", ".pdf")):
        return "slides"
    if "/content/" in low or low.endswith((".md", ".html")):
        return "content"
    return "other"


def is_noise_fact(text: str) -> bool:
    """True for sync-chatter facts that must never reach memory cards.

    Matches 'X file(s) were added/updated/posted' phrasing in any case,
    plus availability/posted notices ('Week 1 materials are available...').
    Deliberately narrow: real facts ('Final is worth 45%') never match."""
    return bool(_NOISE_RE.search(text or "") or _NOISE_EXTRA_RE.search(text or ""))


_NOISE_RE = re.compile(
    r"\b\d*\s*(files?|slides?|documents?|announcements?)\b.{0,20}"
    r"\b(were|was|has been|have been)\b.{0,20}"
    r"\b(added|updated|posted|synced|uploaded)\b", re.I)
_NOISE_EXTRA_RE = re.compile(
    r"\b(has been posted|have been posted|are available|is available|now includes)\b", re.I)


# ── corpus builder ────────────────────────────────────────────────────
def _strip_html(html: str | None) -> str:
    text = anchors_to_text(html)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _outline_year(rel: str) -> int:
    """Best year guess from the FILENAME only (never the full path — the
    term directory like 2026F/ would match every file)."""
    name = (rel or "").rsplit("/", 1)[-1]
    try:
        years = [int(y) for y in re.findall(r"(?:19|20)\d\d", name)]
    except (TypeError, ValueError):
        return 0
    return max(years) if years else 0


def build_course_corpus(cfg, db, course_id: int,
                        excerpt_chars: int = 12000,
                        other_chars: int = 4000) -> dict:
    """Shrink one course to an LLM-sized corpus (outlines first).

    `other_chars` is deprecated (superseded by the step-5 20K shared budget +
    1500 per-file cap); kept for signature compatibility."""
    course = db.conn.execute(
        "SELECT code, term FROM courses WHERE id=?", (course_id,)).fetchone()
    code, term = course["code"], course["term"]
    blocks: list[dict] = []

    def _read_md(rel: str, cap: int) -> str:
        try:
            return (Path(cfg.data_root) / rel).read_text(
                encoding="utf-8", errors="replace")[:cap]
        except OSError:
            return ""

    # 1. outlines first (filename match): ONE shared budget, max 2 files,
    # current term first (a stale outline's dates are worse than no outline)
    mterm = re.match(r"(\d{4})", term or "")
    try:
        term_year = int(mterm.group(1)) if mterm else 0
    except (TypeError, ValueError):
        term_year = 0
    cands = []
    for r in db.conn.execute(
            "SELECT id, path FROM files WHERE course_id=? ORDER BY id", (course_id,)).fetchall():
        rel = r["path"]
        if OUTLINE_NAME_RE.search(rel or "") and rel.endswith(".md"):
            y = _outline_year(rel)
            cands.append(((abs(y - term_year) if y and term_year else 999), r["id"], rel))
    cands.sort()
    outline_budget = excerpt_chars
    for _, _, rel in cands[:2]:
        if outline_budget <= 0:
            break
        text = _read_md(rel, outline_budget)
        if text.strip():
            blocks.append({"kind": "outline", "path": rel, "text": text})
            outline_budget -= len(text)

    # 1b. syllabus.html by convention (dates may live ONLY here)
    syl = Path(cfg.data_root) / term / code.replace(" ", "") / "syllabus.html"
    try:
        syl_text = _strip_html(syl.read_text(encoding="utf-8", errors="replace"))[:6000]
    except OSError:
        syl_text = ""
    if len(syl_text.strip()) > 40:
        blocks.append({"kind": "syllabus", "path": str(syl), "text": syl_text})

    # 2. undigested announcements + recent ones
    ann_ids: list[int] = []
    for r in db.conn.execute(
            """SELECT id, title, body, body_html, posted_at FROM announcements WHERE course_id=?
               AND (digested_at IS NULL OR posted_at >= datetime('now','-30 days'))
               ORDER BY posted_at DESC LIMIT 10""", (course_id,)).fetchall():
        body = _strip_html(r["body_html"] or r["body"])[:3000]
        if body.strip():
            blocks.append({"kind": "announcement",
                           "path": f"announcement:{code}:{r['title']}",
                           "text": f"TITLE: {r['title']}\nPOSTED: {r['posted_at']}\n{body}"})
            ann_ids.append(r["id"])

    # 3. assignment descriptions with no due date yet
    for r in db.conn.execute(
            "SELECT title, description FROM assignments WHERE course_id=?"
            " AND (due_at IS NULL OR weight IS NULL) ORDER BY id LIMIT 10",
            (course_id,)).fetchall():
        desc = _strip_html(r["description"] or "")[:3000]
        if len(desc.strip()) > 40:
            blocks.append({"kind": "assignment",
                           "path": f"assignment:{code}:{r['title']}", "text": desc})

    # 4. module HTML descriptions
    for r in db.conn.execute(
            """SELECT title, description FROM content_nodes WHERE course_id=?
               AND node_type='module' AND description IS NOT NULL ORDER BY id LIMIT 20""",
            (course_id,)).fetchall():
        text = _strip_html(r["description"])[:2000]
        if len(text.strip()) > 80:
            blocks.append({"kind": "content", "path": f"module:{code}:{r['title']}",
                           "text": text})

    # 5. other files: date/policy lines only (md + on-disk html).
    # Per-file cap 1500 (one giant deck can't eat the course), shared 20K.
    budget = 20000
    for r in db.conn.execute(
            "SELECT path FROM files WHERE course_id=? "
            "AND (path LIKE '%.md' OR path LIKE '%.html') ORDER BY id DESC",
            (course_id,)).fetchall():
        rel = r["path"]
        if OUTLINE_NAME_RE.search(rel or ""):
            continue
        if budget <= 0:
            break
        try:
            raw_text = (Path(cfg.data_root) / rel).read_text(
                encoding="utf-8", errors="replace")
            if rel.endswith(".html"):
                raw_text = _strip_html(raw_text)
            else:
                # Single-line HTML tables (external parser output) pack a whole
                # table into one giant line; char-caps then keep the head and
                # evict the date rows. Split rows first so each matches alone.
                raw_text = re.sub(r"</tr\s*>", "</tr>\n", raw_text, flags=re.I)
            lines = raw_text.splitlines()
        except OSError:
            continue
        keep: list[str] = []
        hits = 0
        idx: dict[int, None] = {}
        for i, ln in enumerate(lines):
            if DATE_LINE_RE.search(ln) or POLICY_LINE_RE.search(ln):
                hits += 1
                if i > 0:
                    idx[i - 1] = None
                idx[i] = None
                if i + 1 < len(lines):
                    idx[i + 1] = None
        # Hard-date lines first: keyword fluff must never evict real dates.
        order = sorted(idx, key=lambda i: (not _HARD_DATE_RE.search(lines[i]), i))
        chunk = "\n".join(lines[i] for i in order)[:1500]
        if len(chunk.strip()) > 40:
            blocks.append({"kind": "other", "path": rel, "text": chunk, "dates": hits})
            budget -= len(chunk)

    return {"course_id": course_id, "code": code, "term": term,
            "today": datetime.date.today().isoformat(),
            "ann_ids": ann_ids, "blocks": blocks}


# ── miner prompt + strict parser ──────────────────────────────────────
MINER_SYSTEM = (
    "You are the memory miner for a student's course assistant. "
    "Input is a corpus of course material (outline, assignments, announcements, module pages, slide excerpts). "
    "Output durable memory + schedule rows the student will rely on for months. "
    "QUALITY BAR (most important rule): only add information the student would act on or ask about weeks from now — "
    "grading breakdowns, exam dates and weights, assignment due dates, late/penalty policies, "
    'accommodation rules, instructor contact and office hours, recurring class times (as facts ONLY — the timetable already exists; NEVER emit them as events). '
    "SKIP everything else: file listings, 'X was posted', slide coverage summaries, "
    "generic course descriptions, one-off instructions with no date. "
    "EMPTY IS CORRECT: if nothing in the corpus clears the bar, return empty arrays. "
    "Never invent filler to look productive; never restate the input. "
    "DATES: emit starts_at/due_at as YYYY-MM-DD or YYYY-MM-DDTHH:MM only, resolved against TODAY; "
    "never 'tomorrow/next week'. Only dates explicitly stated in the corpus. "
    "Schedule rows (events/exams/assignment_updates) need confidence >= 0.7; facts need >= 0.5. "
    "Lab-section variants collapse to ONE event with sections in notes. "
    "category must be one of general,scheduling,grading,course-policy,prof-note,exam,assignment,logistics. "
    'Return STRICT JSON: {"facts": [{"fact": str, "category": str, "confidence": float}], '
    '"events": [{"title": str, "starts_at": str, "ends_at": str|None, "kind": str, "notes": str|None, "confidence": float}], '
    '"exams": [{"title": str, "starts_at": str, "weight": float|None, "notes": str|None, "confidence": float}], '
    '"assignment_updates": [{"title": str, "due_at": str|None, "weight": float|None, "confidence": float}]}. '
    'event kind must be one of class,assignment,exam,personal.'
)

_CATS = {"general", "scheduling", "grading", "course-policy",
         "prof-note", "exam", "assignment", "logistics"}
_DATE_RE = re.compile(r"^20\d\d-\d\d-\d\d(T\d\d:\d\d)?$")


def parse_miner_output(raw: str) -> dict:
    """Parse miner JSON strictly; coerce junk, never raise on model garbage."""
    import json as _json
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\n?|\n?```$", "", text).strip()
    try:
        data = _json.loads(text)
    except Exception:
        return {"facts": [], "events": [], "exams": [], "assignment_updates": []}
    if not isinstance(data, dict):
        return {"facts": [], "events": [], "exams": [], "assignment_updates": []}

    facts = []
    for f in (data.get("facts") or [])[:30]:
        fact = str(f.get("fact") or "").strip()
        if len(fact) < 10:
            continue
        cat = f.get("category") if f.get("category") in _CATS else "general"
        try:
            conf = min(1.0, max(0.0, float(f.get("confidence", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        if conf < 0.5:  # quality-bar floor: guesses never become memory
            continue
        facts.append({"fact": fact, "category": cat, "confidence": conf})

    events = []
    for e in (data.get("events") or [])[:30]:
        title = str(e.get("title") or "").strip()
        starts = str(e.get("starts_at") or "").strip()
        if not title or not _DATE_RE.match(starts):
            continue
        try:
            conf = float(e.get("confidence", 0.9))
        except (TypeError, ValueError):
            conf = 0.0
        if conf < 0.7:  # auto-add bar: uncertain schedule rows never enter the calendar
            continue
        kind = e.get("kind") or "assignment"
        if kind not in ("class", "assignment", "exam", "personal"):
            kind = "assignment"
        if kind in ("class", "personal"):
            continue  # recurring meetings live in course_sessions, never the mined calendar
        events.append({"title": title, "starts_at": starts,
                       "ends_at": e.get("ends_at"), "kind": kind,
                       "notes": e.get("notes"), "confidence": conf})

    exams = []
    for x in (data.get("exams") or [])[:10]:
        title = str(x.get("title") or "").strip()
        starts = str(x.get("starts_at") or "").strip()
        if not title or not _DATE_RE.match(starts):
            continue
        try:
            xconf = float(x.get("confidence", 0.9))
        except (TypeError, ValueError):
            xconf = 0.0
        if xconf < 0.7:
            continue
        try:
            w = float(x["weight"]) if x.get("weight") is not None else None
        except (TypeError, ValueError):
            w = None
        exams.append({"title": title, "starts_at": starts, "weight": w,
                      "notes": x.get("notes"), "confidence": xconf})

    updates = []
    for u in (data.get("assignment_updates") or [])[:20]:
        title = str(u.get("title") or "").strip()
        if not title:
            continue
        due = str(u.get("due_at") or "").strip() or None
        if due and not _DATE_RE.match(due):
            due = None
        try:
            w = float(u["weight"]) if u.get("weight") is not None else None
        except (TypeError, ValueError):
            w = None
        try:
            uconf = float(u.get("confidence", 0.9))
        except (TypeError, ValueError):
            uconf = 0.0
        if uconf < 0.7:  # auto-add bar: uncertain due dates never backfill
            continue
        if due or w is not None:
            updates.append({"title": title, "due_at": due, "weight": w})
    return {"facts": facts, "events": events, "exams": exams,
            "assignment_updates": updates}


# ── applier ───────────────────────────────────────────────────────────
def _norm_title(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip().casefold())
    return re.sub(r"[^a-z0-9 ]", "", s)


def _norm_dt(s: str) -> str:
    """Normalize datetime strings so format variants hash identically:
    strip seconds (`...T09:00:00` -> `...T09:00`) and stray whitespace."""
    s = (s or "").strip()
    m = re.match(r"^(20\d\d-\d\d-\d\dT\d\d:\d\d)(:\d\d)?(.*)$", s)
    return (m.group(1) + m.group(3)).strip() if m else s


def _titles_match(want: str, have: str) -> bool:
    """Whole-token match: every token of the shorter title must appear as a
    whole token of the longer one. Lab 1 matches 'Lab 1 – HTML+CSS' but NOT
    'Lab 10' (a wrong due_at backfill is worse than a missing one)."""
    w, h = _norm_title(want), _norm_title(have)
    if not w or not h:
        return False
    if w == h:
        return True
    short, long = (w, h) if len(w) <= len(h) else (h, w)
    toks = set(long.split())
    return all(t in toks for t in short.split())


_MONTH_NAMES = {"01": ("jan", "january"), "02": ("feb", "february"), "03": ("mar", "march"),
                "04": ("apr", "april"), "05": ("may", "may"), "06": ("jun", "june"),
                "07": ("jul", "july"), "08": ("aug", "august"), "09": ("sep", "september"),
                "10": ("oct", "october"), "11": ("nov", "november"), "12": ("dec", "december")}


_DATE_HINT_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|"
    r"march|april|june|july|august|september|october|november|december)\b"
    r"|\b20\d\d-\d\d-\d\d\b", re.I)


def _fact_mentions_date(fact: str, due_at: str) -> bool:
    """True when the fact text contains the due date in any common phrasing
    (10-23, 10/23, Oct 23, October 23, zero-padded variants), OR when the
    fact mentions no date at all (silent facts can't contradict).
    Unparseable due dates and invalid months can't be judged — never flag.
    NOTE: numeric-only dates (10/23) without a month name are NOT treated as
    date evidence — they're indistinguishable from scores like 8/10."""
    m = re.match(r"^(20\d\d)-(\d\d)-(\d\d)", due_at or "")
    if not m:
        return True
    _, mo, d = m.groups()
    pair = _MONTH_NAMES.get(mo)
    if not pair:
        return True
    short, long = pair
    day = d.lstrip("0")
    if not day:
        return True
    cands = [f"{mo}-{d}", f"{mo}/{d}",
             f"{short} {day}", f"{long} {day}",
             f"{short} {d}", f"{long} {d}"]
    low = (fact or "").casefold()
    if any(c in low for c in cands):
        return True
    return not bool(_DATE_HINT_RE.search(low))


def _truncate_blocks(blocks: list[dict], limit: int) -> list[dict]:
    """Keep whole blocks within a char budget — oversized blocks are SKIPPED
    (not break): one giant announcement must not void smaller dated blocks."""
    out, total = [], 0
    for b in blocks:
        n = len(b.get("text", ""))
        if total + n > limit:
            continue
        out.append(b)
        total += n
    return out


def retire_noise_facts(db, course_id: int | None = None) -> int:
    """Deactivate active facts matching the noise filter (pre-mining digest
    debt). Audited per row so the cleanup is reversible from audit_log."""
    if course_id:
        rows = db.conn.execute(
            "SELECT id, course_id, fact FROM memory_facts WHERE is_active=1 AND course_id=?",
            (course_id,)).fetchall()
    else:
        rows = db.conn.execute(
            "SELECT id, course_id, fact FROM memory_facts WHERE is_active=1").fetchall()
    n = 0
    for r in rows:
        if is_noise_fact(r["fact"]):
            db.conn.execute("UPDATE memory_facts SET is_active=0 WHERE id=?", (r["id"],))
            db.audit("sync", "memory_facts", r["id"], "retire-noise",
                     {"fact": r["fact"][:200]})
            n += 1
    db.conn.commit()
    return n


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _stem(tok: str) -> str:
    """Crude plural stem (topics->topic) so rewordings match. Alpha-only,
    length-guarded: numbers, months and short words never change."""
    if tok.isalpha() and len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok
_MONTH_TOKS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept",
                "oct", "nov", "dec", "january", "february", "march", "april",
                "june", "july", "august", "september", "october", "november", "december"}


def _norm_tokens(text: str) -> set:
    """Stemmed token set with numbers canonicalised by VALUE.

    "Assignment 01" (a Brightspace dropbox name) and "Assignment 1: Packet
    Analysis and an Email Client" (the miner's descriptive title) are the SAME
    deadline. Left as strings, '01' != '1', so BOTH the numeric-subset guard
    and the overlap ratio rejected the pair and the deadline rendered twice.
    Canonicalising here fixes the guard and the ratio in one place.
    """
    out: set = set()
    for t in _TOKEN_RE.findall((text or "").casefold()):
        s = _stem(t)
        out.add(str(int(s)) if s.isdigit() else s)
    return out


def _fact_dupes(new_text: str, existing_text: str, threshold: float = 0.8) -> bool:
    """True when new_text restates existing_text. Different specifics
    (dates, weights, counts) always survive; pure rewordings don't."""
    nt = _norm_tokens(new_text)
    et = _norm_tokens(existing_text)
    if not nt or not et:
        return False
    short, long = (nt, et) if len(nt) <= len(et) else (et, nt)
    spec = lambda toks: {t for t in toks if t in _MONTH_TOKS or t.isdigit()}
    if not spec(short) <= spec(long):
        return False
    return len(short & long) / len(short) >= threshold


_ASSIGNED_SKIP_RE = re.compile(
    r"\b(demo|demos|tutorial|lecture|review|session|quiz|exam|midterm|final)\b", re.I)


def _annotate_assigned_date(db, course_id: int, title: str, starts_at: str,
                            kind: str, rowid: int, assigns: list) -> None:
    """Prefix notes with 'Assigned <date>; due <date>.' when an assignment-kind
    event lands on a DIFFERENT date than its assignment's due date (released/
    assigned-date events). Same-date due events pass through untouched. Demo,
    tutorial and exam-titled events are never annotated (different occasion)."""
    if kind != "assignment":
        return
    if _ASSIGNED_SKIP_RE.search(title or ""):
        return
    for a in assigns:
        due = a["due_at"]
        if not due or not _titles_match(title, a["title"]):
            continue
        if _norm_dt(starts_at or "")[:10] == _norm_dt(due)[:10]:
            return
        prefix = f"Assigned {_norm_dt(starts_at or '')[:10]}; due {_norm_dt(due)[:10]}. "
        db.conn.execute(
            "UPDATE events SET notes = ? || COALESCE(notes, '') WHERE id=?",
            (prefix, rowid))
        return


def _insert_event(db, course_id: int, code: str, title: str, starts_at: str,
                  kind: str = "assignment", ends_at: str | None = None,
                  notes: str | None = None) -> int | None:
    """Insert one event with normalized dedupe. Returns row id, or None on dupe/skip."""
    title = (title or "").strip()
    starts = (starts_at or "").strip()
    if not title or not starts:
        return None
    dup = db.conn.execute(
        "SELECT 1 FROM events WHERE course_id=? AND lower(title)=lower(?)"
        " AND substr(starts_at,1,10)=substr(?,1,10)",
        (course_id, title, starts)).fetchone()
    if dup:
        return None
    for er in db.conn.execute(
            "SELECT title FROM events WHERE course_id=?"
            " AND substr(starts_at,1,10)=substr(?,1,10)",
            (course_id, starts)).fetchall():
        if _fact_dupes(title, er["title"], 0.6):
            return None
    if kind == "exam":
        for xr in db.conn.execute(
                "SELECT title FROM exams WHERE course_id=?"
                " AND substr(starts_at,1,10)=substr(?,1,10)",
                (course_id, starts)).fetchall():
            if _fact_dupes(title, xr["title"], 0.6):
                return None
    uid = stable_uid(code, title, _norm_dt(starts))
    cur = db.conn.execute(
        "INSERT OR IGNORE INTO events (course_id, kind, title, starts_at, ends_at, notes, ics_uid)"
        " VALUES (?,?,?,?,?,?,?)",
        (course_id, kind, title, starts, ends_at, notes, uid))
    if not cur.rowcount:
        return None
    db.audit("sync", "events", cur.lastrowid, "mine-insert",
             {"course_id": course_id, "title": title, "starts_at": starts, "uid": uid})
    return cur.lastrowid


def apply_mining(db, course_id: int, mined: dict, source: str, ann_ids: list[int] | None = None, raw: str | None = None) -> dict:
    """Apply parsed miner output: facts, events, exams, assignment backfill.

    Idempotent: re-applying the same output returns all zeros. Every write
    is audited (actor='sync'). `course_id` is ALWAYS the mined course."""
    res = {"facts": 0, "events": 0, "exams": 0, "assignments": 0, "items": []}

    def note_item(kind: str, title: object, detail: object = None,
                  ref_id: int | None = None, href_target: int | None = None,
                  starts_at: object = None) -> None:
        res["items"].append({
            "kind": kind, "title": str(title or "").strip(),
            "detail": str(detail).strip() if detail else None,
            "ref_id": ref_id, "href_target": href_target,
            "starts_at": str(starts_at or "").strip() or None,
        })

    course = db.conn.execute(
        "SELECT code FROM courses WHERE id=?", (course_id,)).fetchone()
    code = course["code"] if course else str(course_id)
    assigns = db.conn.execute(
        "SELECT id, title, due_at, weight FROM assignments WHERE course_id=?",
        (course_id,)).fetchall()
    # Plain strings, and appended to as we insert: the snapshot is taken once
    # BEFORE this loop, so without appending, two rewordings of the same fact
    # inside ONE model response both land (the same-batch blind spot).
    existing_facts = [
        r["fact"] for r in db.conn.execute(
            "SELECT fact FROM memory_facts WHERE course_id=? AND is_active=1",
            (course_id,)).fetchall()
    ]

    for f in mined.get("facts", []):
        fact = str(f.get("fact", "")).strip()
        if not fact or is_noise_fact(fact):
            continue
        dup = db.conn.execute(
            "SELECT 1 FROM memory_facts WHERE course_id=? AND fact=? AND is_active=1",
            (course_id, fact)).fetchone()
        if dup:
            continue
        if any(_fact_dupes(fact, ex) for ex in existing_facts):
            continue
        try:
            conf = min(1.0, max(0.0, float(f.get("confidence", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        cur = db.conn.execute(
            "INSERT INTO memory_facts (course_id, fact, category, confidence, source) VALUES (?,?,?,?,?)",
            (course_id, fact, f.get("category") or "general", conf, source))
        res["facts"] += 1
        note_item("fact", fact, detail=f.get("category"), ref_id=cur.lastrowid)
        db.audit("sync", "memory_facts", cur.lastrowid, "mine-insert",
                 {"course_id": course_id, "fact": fact})
        existing_facts.append(fact)  # so the NEXT fact in this batch sees it

    for e in mined.get("events", []):
        if (e.get("kind") or "assignment") in ("class", "personal"):
            continue
        kind = e.get("kind") or "assignment"
        if kind not in ("assignment", "exam"):
            kind = "assignment"
        rowid = _insert_event(db, course_id, code, e.get("title"), e.get("starts_at"),
                              kind=kind, ends_at=e.get("ends_at"), notes=e.get("notes"))
        if rowid:
            res["events"] += 1
            note_item("event", e.get("title"), detail=e.get("notes"),
                      ref_id=rowid, starts_at=e.get("starts_at"))
            _annotate_assigned_date(db, course_id, e.get("title"), e.get("starts_at"),
                                    kind, rowid, assigns)

    for x in mined.get("exams", []):
        xtitle = str(x.get("title") or "").strip()
        xstarts = str(x.get("starts_at") or "").strip()
        if not xtitle or not xstarts:
            continue
        dup = db.conn.execute(
            "SELECT 1 FROM exams WHERE course_id=? AND lower(title)=lower(?)"
            " AND substr(starts_at,1,10)=substr(?,1,10)",
            (course_id, xtitle, xstarts)).fetchone()
        if not dup:
            for xr in db.conn.execute(
                    "SELECT title FROM exams WHERE course_id=?"
                    " AND substr(starts_at,1,10)=substr(?,1,10)",
                    (course_id, xstarts)).fetchall():
                # 0.5 (not 0.6): same-day exams sharing a title word are one
                # exam; numbers/months still veto via the specifics rule.
                if _fact_dupes(xtitle, xr["title"], 0.5):
                    dup = True
                    break
        if dup:
            continue
        try:
            xw = float(x["weight"]) if x.get("weight") is not None else None
        except (TypeError, ValueError):
            xw = None
        cur = db.conn.execute(
            "INSERT INTO exams (course_id, title, starts_at, weight, notes, source)"
            " VALUES (?,?,?,?,?, 'ai')",
            (course_id, xtitle, xstarts, xw, x.get("notes")))
        res["exams"] += 1
        note_item("exam", xtitle, detail=x.get("notes"),
                  ref_id=cur.lastrowid, starts_at=xstarts)
        db.audit("sync", "exams", cur.lastrowid, "mine-insert",
                 {"course_id": course_id, "title": xtitle, "starts_at": xstarts})

    assigns = db.conn.execute(
        "SELECT id, title, due_at, weight FROM assignments WHERE course_id=?",
        (course_id,)).fetchall()
    for u in mined.get("assignment_updates", []):
        want = _norm_title(u.get("title"))
        if len(want) < 4:
            continue
        target = None
        for a in assigns:
            if _titles_match(u.get("title"), a["title"]):
                target = a
                break
        if not target:
            # No Brightspace row (dropbox sync gap): create a miner-owned row
            # so the date enters the schedule instead of evaporating. A later
            # sync adopts it by title (upsert_assignment fallback).
            title = str(u.get("title") or "").strip()
            if not title:
                continue
            try:
                uw = float(u["weight"]) if u.get("weight") is not None else None
            except (TypeError, ValueError):
                uw = None
            if not u.get("due_at") and uw is None:
                continue
            cur = db.conn.execute(
                "INSERT INTO assignments (course_id, title, due_at, weight, source)"
                " VALUES (?,?,?,?, 'ai')",
                (course_id, title, u.get("due_at"), uw))
            res["assignments"] += 1
            note_item("assignment", title, detail=u.get("due_at"),
                      href_target=cur.lastrowid, starts_at=u.get("due_at"))
            db.audit("sync", "assignments", cur.lastrowid, "mine-insert",
                     {"title": title, "due_at": u.get("due_at"), "weight": uw})
            if u.get("due_at"):
                eid = _insert_event(db, course_id, code, title, u["due_at"],
                                    kind="assignment", notes="Backfilled from course materials")
                if eid:
                    res["events"] += 1
            assigns.append({"id": cur.lastrowid, "title": title,
                            "due_at": u.get("due_at"), "weight": uw})
            continue
        sets: dict = {}
        if u.get("due_at") and not target["due_at"]:
            sets["due_at"] = u["due_at"]
        if u.get("weight") is not None and target["weight"] is None:
            try:
                sets["weight"] = float(u["weight"])
            except (TypeError, ValueError):
                pass
        if sets:
            db.conn.execute(
                f"UPDATE assignments SET {', '.join(k + '=?' for k in sets)},"
                " updated_at=datetime('now') WHERE id=?",
                (*sets.values(), target["id"]))
            res["assignments"] += 1
            note_item("assignment", target["title"],
                      detail=", ".join(f"{k}={v}" for k, v in sets.items()),
                      href_target=target["id"], starts_at=sets.get("due_at"))
            db.audit("sync", "assignments", target["id"], "mine-backfill",
                     {"before": {"due_at": target["due_at"], "weight": target["weight"]},
                      "after": sets})
            if sets.get("due_at"):
                eid = _insert_event(db, course_id, code, target["title"], sets["due_at"],
                                    kind="assignment", notes="Backfilled from course materials")
                if eid:
                    res["events"] += 1
                for fr in db.conn.execute(
                        "SELECT fact FROM memory_facts WHERE course_id=? AND is_active=1",
                        (course_id,)).fetchall():
                    if _titles_match(target["title"], fr["fact"]) and not _fact_mentions_date(fr["fact"], sets["due_at"]):
                        db.audit("sync", "assignments", target["id"], "mine-conflict",
                                 {"title": target["title"], "backfilled_due_at": sets["due_at"],
                                  "contradicting_fact": fr["fact"]})
                        print(f"  mining conflict: {target['title']} backfilled {sets['due_at']}"
                              f" vs fact: {fr['fact'][:120]}")
                        break
        else:
            confirmed = u.get("due_at")
            if (confirmed and target["due_at"]
                    and _norm_dt(confirmed)[:10] == _norm_dt(target["due_at"])[:10]):
                eid = _insert_event(db, course_id, code, target["title"], target["due_at"],
                                    kind="assignment", notes="Backfilled from course materials")
                if eid:
                    res["events"] += 1
    if ann_ids:
        db.conn.executemany(
            "UPDATE announcements SET digested_at=datetime('now') WHERE id=?",
            [(i,) for i in ann_ids])
    if raw:
        db.audit("sync", "mine_run", course_id, "mine-run",
                 {"source": source,
                  "counts": {k: res[k] for k in ("facts", "events", "exams", "assignments")},
                  "raw": (raw or "")[:4000]})
    db.conn.commit()
    return res
