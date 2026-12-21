"""A quiet sync must still produce a digest worth reading.

The digest was built only from the deltas one run observed, so a night where
Brightspace changed nothing produced an empty page even though a paper was due
on Thursday and an announcement from three days earlier still mattered.
Announcements are also digested once (`digest_announcement_days` is
self-limiting), so an already-digested post could never come back.

`build_standing_cards()` therefore reads the DB: deadlines inside the forward
window, announcements inside the backward window, whether or not this run
touched them.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from sync.report import ChangeCard, SyncReport, render_digest_fallback
from sync.standing import build_standing_cards

TZ = ZoneInfo("America/Toronto")


class Cfg:
    timezone = "America/Toronto"
    digest_days_ahead = 14
    digest_days_back = 7

    def llm_endpoints(self):
        return []


def _conn():
    c = sqlite3.connect(":memory:")
    c.executescript(
        """
        CREATE TABLE courses (id INTEGER PRIMARY KEY, code TEXT);
        CREATE TABLE assignments (id INTEGER PRIMARY KEY, course_id INTEGER,
            title TEXT, due_at TEXT, status TEXT, source TEXT,
            brightspace_folder_id INTEGER);
        CREATE TABLE exams (id INTEGER PRIMARY KEY, course_id INTEGER,
            title TEXT, starts_at TEXT, source TEXT DEFAULT 'manual');
        CREATE TABLE announcements (id INTEGER PRIMARY KEY, course_id INTEGER,
            title TEXT, posted_at TEXT);
        INSERT INTO courses VALUES (5,'ECE 4436A');
        INSERT INTO courses VALUES (12,'SE 3351A');
        """
    )
    return c


def _in(days: float, hour: int = 23, minute: int = 59) -> str:
    """An ISO-UTC deadline that many days from now."""
    d = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _ago(days: float) -> str:
    d = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_upcoming_deadline_is_included_when_nothing_changed():
    c = _conn()
    c.execute("INSERT INTO assignments VALUES (92,5,'Assignment 03',?,'open','brightspace',132065)",
              (_in(3),))
    cards = build_standing_cards(Cfg(), c)
    assert [card.title for card in cards] == ["Assignment 03"]
    assert cards[0].kind == "assignment"
    assert "Due" in cards[0].detail


def test_recent_announcement_comes_back_even_though_already_digested():
    c = _conn()
    c.execute("INSERT INTO announcements VALUES (519,5,'Individual Report Folder Now Open',?)",
              (_ago(3),))
    cards = build_standing_cards(Cfg(), c)
    assert [card.kind for card in cards] == ["announcement"]
    assert cards[0].href == "/courses/5#announcement-519"


def test_windows_are_respected_in_both_directions():
    c = _conn()
    c.execute("INSERT INTO assignments VALUES (1,5,'far future',?,'open','brightspace',1)",
              (_in(40),))
    c.execute("INSERT INTO announcements VALUES (2,5,'stale notice',?)", (_ago(30),))
    assert build_standing_cards(Cfg(), c) == []


def test_zero_days_disables_the_section():
    class Off(Cfg):
        digest_days_ahead = 0
        digest_days_back = 0

    c = _conn()
    c.execute("INSERT INTO assignments VALUES (1,5,'soon',?,'open','brightspace',1)", (_in(2),))
    assert build_standing_cards(Off(), c) == []


def test_real_folder_beats_the_miners_prose():
    """The mined row carries local wall time and no folder; it must lose."""
    c = _conn()
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    day = soon.astimezone(TZ).date().isoformat()
    c.execute("INSERT INTO assignments VALUES (89,5,'Assignment 3 team submission and individual reports due',?,'open','ai',NULL)",
              (f"{day}T23:59",))
    c.execute("INSERT INTO assignments VALUES (92,5,'Assignment 03',?,'open','brightspace',132065)",
              (f"{day}T23:59:59.000Z",))
    cards = [card for card in build_standing_cards(Cfg(), c) if card.kind == "assignment"]
    assert [card.title for card in cards] == ["Assignment 03"]
    assert cards[0].href == "/courses/5/assignments/92"


def test_mined_exam_keeps_its_evening_wall_time_and_links_to_schedule():
    """The miner writes 19:00 local; reading it as UTC showed a 14:00 final,
    and the card pointed at /assignments/{exams.id}."""
    c = _conn()
    soon = (dt.datetime.now(TZ) + dt.timedelta(days=2)).date().isoformat()
    c.execute("INSERT INTO exams (id, course_id, title, starts_at, source)"
              " VALUES (14,12,'SE 3351A Final Exam',?,'ai')", (f"{soon}T19:00",))
    cards = build_standing_cards(Cfg(), c)
    assert [card.kind for card in cards] == ["exam"]
    assert "19:00" in cards[0].detail
    assert cards[0].href == "/courses/12#schedule"


def test_naive_miner_time_is_read_as_local_not_utc():
    """A mined '23:59' is wall time; reading it as UTC showed 18:59."""
    from sync.standing import _when

    assert _when("2026-12-06T23:59", TZ, TZ) == "Sun Dec 06, 23:59"
    assert _when("2026-12-06T23:59", TZ, dt.timezone.utc) == "Sun Dec 06, 18:59"


def test_two_different_folders_on_one_evening_both_survive():
    c = _conn()
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    day = soon.astimezone(TZ).date().isoformat()
    c.execute("INSERT INTO assignments VALUES (92,5,'Assignment 03',?,'open','brightspace',132065)",
              (f"{day}T23:59:59.000Z",))
    c.execute("INSERT INTO assignments VALUES (96,5,'Assignment 3: Individual Report',?,'open','brightspace',133067)",
              (f"{day}T23:59:59.000Z",))
    cards = [card for card in build_standing_cards(Cfg(), c) if card.kind == "assignment"]
    assert {card.title for card in cards} == {"Assignment 03", "Assignment 3: Individual Report"}


def test_deadlines_are_ordered_soonest_first():
    c = _conn()
    c.execute("INSERT INTO assignments VALUES (1,5,'later',?,'open','brightspace',1)", (_in(9),))
    c.execute("INSERT INTO assignments VALUES (2,5,'sooner',?,'open','brightspace',2)", (_in(1),))
    titles = [card.title for card in build_standing_cards(Cfg(), c)]
    assert titles == ["sooner", "later"]


def test_quiet_run_digest_is_not_empty():
    c = _conn()
    c.execute("INSERT INTO assignments VALUES (92,5,'Assignment 03',?,'open','brightspace',132065)",
              (_in(3),))
    c.execute("INSERT INTO announcements VALUES (519,5,'Exam format posted',?)", (_ago(2),))
    report = SyncReport(
        run_id=1, started_at="", finished_at="", duration_s=0.0, trigger="cron",
        status="ok", courses_checked=6, courses_changed=0, stats={},
        changes=[], failures=[], standing=build_standing_cards(Cfg(), c))
    md = render_digest_fallback(report)
    assert "Assignment 03" in md
    assert "Exam format posted" in md
    assert "Nothing new in Brightspace since the last sync." in md
    assert "## Recently posted" in md


def test_change_already_reported_is_not_duplicated_by_standing_context():
    c = _conn()
    c.execute("INSERT INTO assignments VALUES (92,5,'Assignment 03',?,'open','brightspace',132065)",
              (_in(3),))
    already = ChangeCard("c1", 5, "ECE 4436A", "assignment", "Assignment 03", "", "/x")
    cards = build_standing_cards(Cfg(), c, skip=[already])
    assert cards == []


def test_standing_cards_reach_the_model_payload():
    """build_change_cards must include them, fresh first, standing last."""
    from sync.report import build_change_cards

    report = SyncReport(
        run_id=1, started_at="", finished_at="", duration_s=0.0, trigger="cron",
        status="ok", courses_checked=1, courses_changed=1, stats={},
        changes=[ChangeCard("", 12, "SE 3351A", "file_new", "new slides", "", "/a")],
        failures=[],
        standing=[ChangeCard("", 5, "ECE 4436A", "assignment", "Assignment 03", "", "/b")])
    cards = build_change_cards(report)
    assert [card.title for card in cards] == ["new slides", "Assignment 03"]
    assert [card.marker for card in cards] == ["c1", "c2"]
