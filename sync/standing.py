"""Standing context for the digest: what is still true, not what just changed.

`build_change_cards()` only knows about the deltas one sync run observed, so a
quiet night produced a digest that said "Nothing new" while a paper was due on
Thursday and an announcement from three days ago still mattered. Announcements
are also digested ONCE (`digest_announcement_days` is self-limiting), so last
week's important post could never reappear.

This module reads the database instead of the report: upcoming deadlines inside
a forward window and announcements inside a backward window, regardless of
whether this particular run touched them.
"""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sync.report import ChangeCard, announcement_href

log = logging.getLogger(__name__)

DEFAULT_DAYS_AHEAD = 14
DEFAULT_DAYS_BACK = 7
_MAX_DEADLINES = 12
_MAX_ANNOUNCEMENTS = 8


def _zone(cfg) -> ZoneInfo:
    name = (getattr(cfg, "timezone", "") or "").strip()
    try:
        return ZoneInfo(name) if name else ZoneInfo("UTC")
    except Exception:
        log.warning("digest: unusable timezone %r, using UTC", name)
        return ZoneInfo("UTC")


def _instant(value: object, naive_local: dt.tzinfo | None = None) -> dt.datetime | None:
    """Parse the mixed shapes D2L gives us: ISO with Z, `space` UTC, date only.

    `naive_local` decides what a value with no zone means. Brightspace sends
    real timestamps (or a 'Z'), which are UTC; the miner writes wall time it
    read out of announcement prose ("11:59 pm"), which is already local. Reading
    that as UTC moved a 23:59 deadline to 18:59.
    """
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return dt.datetime.fromisoformat(s[:-1]).replace(tzinfo=dt.timezone.utc)
        if "T" in s:
            d = dt.datetime.fromisoformat(s)
        elif len(s) == 10:
            d = dt.datetime.fromisoformat(s + "T00:00:00")
        else:
            d = dt.datetime.fromisoformat(s.replace(" ", "T"))
        if d.tzinfo:
            return d
        return d.replace(tzinfo=naive_local or dt.timezone.utc)
    except ValueError:
        return None


def _day(value: object, tz: ZoneInfo, naive_local: dt.tzinfo | None = None) -> str:
    d = _instant(value, naive_local)
    return d.astimezone(tz).date().isoformat() if d else ""


def _when(value: object, tz: ZoneInfo, naive_local: dt.tzinfo | None = None) -> str:
    d = _instant(value, naive_local)
    if not d:
        return ""
    local = d.astimezone(tz)
    stamp = f"{local:%a %b %d, %H:%M}"
    return stamp if local.hour or local.minute else f"{local:%a %b %d}"


def _settings(cfg) -> tuple[int, int]:
    ahead = getattr(cfg, "digest_days_ahead", DEFAULT_DAYS_AHEAD)
    back = getattr(cfg, "digest_days_back", DEFAULT_DAYS_BACK)
    try:
        ahead = int(ahead)
    except (TypeError, ValueError):
        ahead = DEFAULT_DAYS_AHEAD
    try:
        back = int(back)
    except (TypeError, ValueError):
        back = DEFAULT_DAYS_BACK
    return max(0, ahead), max(0, back)


def _norm(title: object) -> str:
    return " ".join(str(title or "").lower().split())


def _already(cards: list[ChangeCard]) -> set[str]:
    """Titles this run already reported, so standing context does not repeat
    them. Compared on title alone: the same deadline can arrive as an
    `assignment` change card and an `event` mined card."""
    return {_norm(c.title) for c in cards or []}


def build_standing_cards(cfg, conn, *, skip: list[ChangeCard] | None = None) -> list[ChangeCard]:
    """Upcoming deadlines and recent announcements, independent of this run."""
    tz = _zone(cfg)
    ahead, back = _settings(cfg)
    today = dt.datetime.now(tz).date()
    horizon = (today + dt.timedelta(days=ahead)).isoformat()
    since = (today - dt.timedelta(days=back)).isoformat()
    have = _already(list(skip or []))
    out: list[ChangeCard] = []

    # Deadlines. Compare date PREFIXES: stored values mix `2026-12-06 23:59:59`
    # with `2026-12-07T04:59:59.000Z`, and 'T' sorts after a space.
    try:
        rows = list(conn.execute(
            """SELECT a.id, a.course_id, c.code, a.title, a.due_at,
                      a.source, a.brightspace_folder_id, 'assignment'
                 FROM assignments a JOIN courses c ON c.id = a.course_id
                WHERE a.due_at IS NOT NULL AND a.due_at <> ''
                  AND substr(a.due_at, 1, 10) >= ?
                  AND substr(a.due_at, 1, 10) <= ?
                  AND (a.status IS NULL OR a.status NOT IN ('submitted','graded'))
                ORDER BY a.due_at""", (today.isoformat(), horizon)).fetchall())
        rows += conn.execute(
            """SELECT e.id, e.course_id, c.code, e.title, e.starts_at,
                      e.source, NULL, 'exam'
                 FROM exams e JOIN courses c ON c.id = e.course_id
                WHERE e.starts_at IS NOT NULL AND e.starts_at <> ''
                  AND substr(e.starts_at, 1, 10) >= ?
                  AND substr(e.starts_at, 1, 10) <= ?
                ORDER BY e.starts_at""", (today.isoformat(), horizon)).fetchall()
    except Exception as exc:
        log.warning("digest: deadline query failed (%s)", exc)
        rows = []

    # A real dropbox folder outranks a row the miner wrote from prose: it has
    # the authoritative due time and the submission link.
    def authority(r) -> tuple:
        folder, source = r[6], r[5]
        return (0 if folder else 1, 0 if source == "brightspace" else 1,
                str(r[4] or ""))

    seen: dict[tuple[int, str], object] = {}
    deadlines: list[tuple[dt.datetime, ChangeCard]] = []
    for r in sorted(rows, key=authority):
        cid, code, title, when, source, folder = r[1], r[2], r[3], r[4], r[5], r[6]
        kind = r[7]
        if _norm(title) in have:
            continue
        # Exams carry their real source too: miner-written rows hold wall time,
        # and reading one as UTC shifted a 19:00 final to 14:00.
        naive_local = tz if source != "brightspace" else dt.timezone.utc
        day = _day(when, tz, naive_local)
        # One line per course per day, except when two DIFFERENT folders fall on
        # that day: the team upload and the individual report are two jobs.
        prev = seen.get((cid, day), "unset")
        if prev != "unset" and not (folder and prev and folder != prev):
            continue
        seen[(cid, day)] = folder or prev
        aid = r[0]
        inst = _instant(when, naive_local) or dt.datetime.max.replace(tzinfo=dt.timezone.utc)
        # Exams are not assignments: /assignments/{id} would use an exams.id
        # against the assignments table. Send them to the schedule view.
        href = (f"/courses/{cid}#schedule" if kind == "exam"
                else f"/courses/{cid}/assignments/{aid}")
        deadlines.append((inst, ChangeCard(
            "", cid, code, kind, str(title),
            f"Due {_when(when, tz, naive_local)}", href)))

    # Soonest first: the list is read top-down under time pressure.
    deadlines.sort(key=lambda pair: pair[0])
    out.extend(card for _, card in deadlines[:_MAX_DEADLINES])

    # Recent announcements, digested or not.
    try:
        ann = conn.execute(
            """SELECT a.id, a.course_id, c.code, a.title, a.posted_at
                 FROM announcements a JOIN courses c ON c.id = a.course_id
                WHERE a.posted_at IS NOT NULL AND a.posted_at <> ''
                  AND substr(a.posted_at, 1, 10) >= ?
                ORDER BY a.posted_at DESC
                LIMIT ?""", (since, _MAX_ANNOUNCEMENTS * 3)).fetchall()
    except Exception as exc:
        log.warning("digest: announcement query failed (%s)", exc)
        ann = []

    added = 0
    for r in ann:
        aid, cid, code, title, posted = r[0], r[1], r[2], r[3], r[4]
        if _norm(title) in have:
            continue
        have.add(_norm(title))
        out.append(ChangeCard("", cid, code, "announcement", str(title),
                              f"Posted {_when(posted, tz)}",
                              announcement_href(cid, aid)))
        added += 1
        if added >= _MAX_ANNOUNCEMENTS:
            break
    return out
