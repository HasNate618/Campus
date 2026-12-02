"""A real dropbox folder must win over a sentence mined from an announcement.

Reported symptom: "why is ECE assignment 3 individual not in campus". The row
existed (an AI-mined "Assignment 3: Individual Report") but _dedupe_deadlines
kept whichever row sorted first by the due_at STRING, and '2026-12-06T23:59'
sorts before '2026-12-07T04:59:59.000Z' even though both are the same local
evening. The authoritative Brightspace row (real folder, marks, submission
link) lost, and the separately-submitted individual report lost with it.
"""
from __future__ import annotations

import pytest

from api.services import _dedupe_deadlines


@pytest.fixture(autouse=True)
def _toronto(monkeypatch):
    """Pin the zone: '2026-12-06T23:59' and '2026-12-07T04:59:59.000Z' are the
    same local evening in Toronto but different UTC days. CI has no settings
    file, so without this the grouping silently changes."""
    monkeypatch.setenv("CAMPUS_TIMEZONE", "America/Toronto")


def _row(id_, title, due, source, folder=None, course_id=5):
    return {"id": id_, "course_id": course_id, "title": title,
            "starts_at": due, "source": source,
            "brightspace_folder_id": folder}


def test_brightspace_row_beats_a_mined_sentence_on_the_same_evening():
    rows = [
        # mined prose, sorts FIRST as a string, no folder
        _row(89, "Assignment 3 team submission and individual reports due", "2026-12-06T23:59", "ai"),
        # the real folder
        _row(92, "Assignment 03", "2026-12-07T04:59:59.000Z", "brightspace", 132065),
    ]
    out = _dedupe_deadlines(rows)
    assert [r["id"] for r in out] == [92]


def test_two_different_folders_are_two_submissions():
    """Team (90 marks) and individual report (10 marks) are separate folders."""
    rows = [
        _row(92, "Assignment 03", "2026-12-07T04:59:59.000Z", "brightspace", 132065),
        _row(100, "Assignment 3: Individual Report", "2026-12-07T04:59:59.000Z",
             "brightspace", 132070),
    ]
    out = _dedupe_deadlines(rows)
    assert {r["id"] for r in out} == {92, 100}


def test_individually_submitted_item_is_not_swallowed_by_the_team_row():
    """The reported case, as it exists in the live DB.

    The individual report folder (133067) was synced and ADOPTED onto the
    miner's row, so row 96 carries a folder id of its own. It was hidden anyway
    because the mined team row sorted first and swallowed both.
    """
    rows = [
        _row(89, "Assignment 3 team submission and individual reports due", "2026-12-06T23:59", "ai"),
        _row(92, "Assignment 03", "2026-12-07T04:59:59.000Z", "brightspace", 132065),
        _row(96, "Assignment 3: Individual Report", "2026-12-07T04:59:59.000Z", "ai", 133067),
    ]
    out = _dedupe_deadlines(rows)
    ids = [r["id"] for r in out]
    assert 92 in ids, "the real folder must be shown"
    assert 96 in ids, "the separately-submitted individual report must be shown"
    assert 89 not in ids, "the mined duplicate sentence is the one to drop"


def test_miner_duplicate_of_the_same_assignment_still_collapses():
    """Punctuation variants of one deadline are still one row."""
    rows = [
        _row(53, "Assignment 1: Packet Analysis and an Email Client", "2026-10-11T23:59", "ai"),
        _row(52, "Assignment 01", "2026-10-20T03:59:59.000Z", "brightspace", 127171),
        _row(54, "Assignment 1 - Packet Analysis and an Email Client", "2026-10-11T23:59", "ai"),
    ]
    out = _dedupe_deadlines(rows)
    # 52 is a different local day (Oct 19 23:59 EDT), so it is not the same
    # deadline; the two mined spellings ARE the same and collapse to one.
    assert 52 in [r["id"] for r in out]
    assert len([r for r in out if r["id"] in (53, 54)]) == 1
