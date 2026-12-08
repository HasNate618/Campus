"""Submission files and marking, mirrored from the LMS dropbox.

The API only returns what this account may see: its own submission, or its
group's. Two failure modes matter and are tested here — a folder that forbids
the read (403) must be RECORDED as such, and a read that breaks outright must
not erase what a previous run stored.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

FOLDER = {"Id": 132065, "Name": "Assignment 03", "IsCategory": False,
          "DueDate": "2026-12-07T04:59:59.000Z", "Attachments": []}

GROUP_SUBMISSIONS = [{
    "Entity": {"Name": "Group 24", "EntityId": 244128, "EntityType": "Group", "Active": True},
    "Status": 1,
    "CompletionDate": None,
    "Feedback": None,
    "Submissions": [
        {"Id": 2239810,
         "SubmittedBy": {"Identifier": "88666", "DisplayName": "Diego Alonso Riehm"},
         "SubmissionDate": "2026-12-07T02:41:23.663Z",
         "Comment": {"Text": "", "Html": ""},
         "Files": [{"FileId": 10373872, "FileName": "24_a3_report.pdf", "Size": 41234}]},
        {"Id": 2240645,
         "SubmittedBy": {"Identifier": "93954", "DisplayName": "Nathan Emmanuel Espejo"},
         "SubmissionDate": "2026-12-07T04:09:00.640Z",
         "Comment": {"Text": "", "Html": ""},
         "Files": [{"FileId": 10373999, "FileName": "24_a3_topo.py", "Size": 900}]},
    ],
}]

MARKED_SUBMISSIONS = [{
    "Entity": {"DisplayName": "Nathan Emmanuel Espejo", "EntityId": 93954,
               "EntityType": "User", "Active": True},
    "Status": 3,
    "CompletionDate": "2026-10-21T13:00:00.000Z",
    "Feedback": {"Files": [], "Links": [], "Score": 95.0, "Feedback": None,
                 "RubricAssessments": [{"RubricId": 13598, "OverallScore": 95.0}]},
    "Submissions": [{"Id": 2200001,
                     "SubmittedBy": {"Identifier": "93954", "DisplayName": "Nathan Emmanuel Espejo"},
                     "SubmissionDate": "2026-10-20T03:00:00.000Z",
                     "Files": [{"FileId": 55, "FileName": "a1.pdf", "Size": 2048}]}],
}]


class FakeResponse:
    def __init__(self, content: bytes, status_code: int = 200):
        self.content = content
        self.status_code = status_code


class FakeClient:
    """Folder list + submissions; downloads return bytes keyed by FileId."""

    def __init__(self, submissions, fail=None):
        self.submissions = submissions
        self.fail = fail            # None | "403" | "boom"

    def le(self, org_unit, path):
        return path

    def lp(self, path):
        return path

    def get(self, path):
        p = str(path)
        if p.rstrip("/").endswith("/dropbox/folders"):
            return [FOLDER]
        if p.rstrip("/").endswith("/submissions"):
            if self.fail == "403":
                from sync.d2l import D2LError
                raise D2LError("403 on " + p)
            if self.fail == "boom":
                raise ValueError("network exploded")
            return self.submissions
        if "/groupcategories" in p or "/categories" in p:
            return []
        if "whoami" in p:
            return {"Identifier": "93954"}
        if "/dropbox/folders/" in p:
            return {"Id": FOLDER["Id"], "Attachments": []}
        return []

    def get_raw(self, path):
        fid = str(path).rsplit("/", 1)[-1]
        body = b"%PDF-1.4 " + fid.encode()
        return FakeResponse(body)


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    from sync.config import Config
    from sync.db import DB
    from sync.sync import SyncEngine

    dbp = tmp_path / "harness.db"
    conn = sqlite3.connect(dbp)
    conn.executescript((REPO / "schema.sql").read_text())
    cid = conn.execute(
        "INSERT INTO courses (code,name,term) VALUES ('ECE 4436A','Networking','2026F')"
    ).lastrowid
    conn.commit()
    conn.close()

    cfg = Config.load()
    monkeypatch.setattr(cfg, "db_path", dbp, raising=False)
    # A settable property: Config.load() (and api.config, which runs on import)
    # coerces data_root, so a read-only property breaks any later import.
    monkeypatch.setattr(type(cfg), "data_root",
                        property(lambda self: tmp_path, lambda self, v: None),
                        raising=False)
    db = DB(dbp)

    def build(client):
        eng = object.__new__(SyncEngine)
        eng.cfg = cfg
        eng.db = db
        eng.client = client
        eng.stats = {"courses_processed": 0, "files_new": 0, "files_changed": 0,
                     "announcements_new": 0, "facts_added": 0, "pdfs_extracted": 0,
                     "grade_values_changed": 0}
        eng.deltas = []
        eng.extraction_failures = []
        eng.content_failures = []
        eng.mining_failures = []
        eng.course_failures = []
        return eng

    yield build, db, cid
    db.close()


def _stored(db, cid):
    row = db.conn.execute(
        "SELECT submissions_json FROM assignments WHERE course_id=?", (cid,)).fetchone()
    assert row is not None, "no assignment row"
    return json.loads(row[0]) if row[0] else None


def test_group_submission_files_are_downloaded_per_submitter(engine):
    build, db, cid = engine
    eng = build(FakeClient(GROUP_SUBMISSIONS))
    eng.sync_dropbox(cid, 201424)

    got = _stored(db, cid)
    assert len(got) == 1
    rec = got[0]
    assert rec["entity"] == "Group 24" and rec["entity_kind"] == "group"
    assert rec["status_label"] == "submitted"
    assert [f["FileName"] for f in rec["files"]] == ["24_a3_report.pdf", "24_a3_topo.py"]

    # each file is filed under the person who submitted it, so two people can
    # hand in the same filename without one clobbering the other
    for f in rec["files"]:
        assert "/Submissions/" in f["local"]
    assert "/Diego Alonso Riehm/" in rec["files"][0]["local"]
    assert "/Nathan Emmanuel Espejo/" in rec["files"][1]["local"]
    assert rec["files"][0]["submitted_by"] == "Diego Alonso Riehm"

    # and they are real files on disk, registered with the corpus
    for f in rec["files"]:
        p = Path(eng.cfg.data_root) / f["local"]
        assert p.exists() and p.stat().st_size > 0, p
        row = db.conn.execute("SELECT kind FROM files WHERE path=?", (f["local"],)).fetchone()
        assert row is not None and row["kind"] == "assignment"


def test_a_marked_submission_carries_its_score(engine):
    build, db, cid = engine
    eng = build(FakeClient(MARKED_SUBMISSIONS))
    eng.sync_dropbox(cid, 201424)

    rec = _stored(db, cid)[0]
    assert rec["score"] == 95.0
    assert rec["status_label"] == "graded"      # derived from the score, not Status=3
    assert rec["rubric"] and rec["rubric"][0]["OverallScore"] == 95.0
    assert rec["files"][0]["FileName"] == "a1.pdf"


def test_a_forbidden_folder_is_recorded_not_guessed(engine):
    """Assignment 02 answers 403 — that is information, not an empty submission."""
    build, db, cid = engine
    eng = build(FakeClient(None, fail="403"))
    eng.sync_dropbox(cid, 201424)

    got = _stored(db, cid)
    assert got == [{"error": "no access"}]


def test_a_broken_read_keeps_what_is_stored(engine):
    build, db, cid = engine
    eng = build(FakeClient(GROUP_SUBMISSIONS))
    eng.sync_dropbox(cid, 201424)
    good = _stored(db, cid)
    assert good and len(good[0]["files"]) == 2

    # second run: the submissions call blows up. The stored mirror must survive
    # (submissions_json is COALESCEd, None means "could not read").
    eng2 = build(FakeClient(None, fail="boom"))
    eng2.sync_dropbox(cid, 201424)
    assert _stored(db, cid) == good


def test_the_api_shapes_the_submission_out_of_json(engine):
    """The row holds JSON; the API must hand the client a parsed list.

    Asserted on the parser rather than through get_assignment(), which reads the
    deployment's database (api.config), not this test's temp one.
    """
    build, db, cid = engine
    from api.services import _parse_assignment

    eng = build(FakeClient(MARKED_SUBMISSIONS))
    eng.sync_dropbox(cid, 201424)

    row = dict(db.conn.execute(
        "SELECT * FROM assignments WHERE course_id=?", (cid,)).fetchone())
    out = _parse_assignment(row)
    assert isinstance(out["submissions"], list)
    assert out["submissions"][0]["score"] == 95.0
    assert out["submissions"][0]["files"][0]["local"].endswith("a1.pdf")
    assert "submissions_json" not in out      # the raw column never leaks


def test_the_api_applies_the_sync_migrations(monkeypatch, tmp_path):
    """The API reads with plain sqlite3 — it must still see columns _migrate adds.

    A DB seeded before submissions_json existed has to gain it at API startup,
    otherwise the sync writes a column no read path can use.
    """
    import sqlite3 as sq

    from api import db as api_db

    dbp = tmp_path / "old.db"
    conn = sq.connect(dbp)
    conn.executescript((REPO / "schema.sql").read_text())
    # simulate the older schema
    conn.execute("ALTER TABLE assignments DROP COLUMN submissions_json")
    conn.commit()
    conn.close()
    assert "submissions_json" not in {r[1] for r in sq.connect(dbp).execute(
        "PRAGMA table_info(assignments)")}

    monkeypatch.setattr(api_db, "DB_PATH", dbp)
    api_db.ensure_schema()

    cols = {r[1] for r in sq.connect(dbp).execute("PRAGMA table_info(assignments)")}
    assert "submissions_json" in cols


def test_course_material_outranks_your_own_submission():
    """Equal relevance: the material wins, your report follows it.

    Submissions are in the corpus on purpose (so "what did I argue in A1" can be
    answered), but a question about the material must not be answered with your
    own write-up of it.
    """
    from sync.search import _demote_submissions

    class Row(dict):
        pass

    lecture = Row(id=1, ref="2026F/ECE4436A/Lectures/Chapter 03.md", text="transport layer")
    mine = Row(id=2, ref="2026F/ECE4436A/Assignments/Assignment 03/"
                        "Submissions/Nathan Emmanuel Espejo/report.md", text="transport layer")
    ranked = [(0.80, lecture), (0.80, mine)]

    out = _demote_submissions(ranked, 5)
    assert [r["id"] for _, r in out] == [1, 2]

    # a clearly better submission still beats a weak lecture chunk
    out2 = _demote_submissions([(0.30, lecture), (0.95, mine)], 5)
    assert [r["id"] for _, r in out2] == [2, 1]
