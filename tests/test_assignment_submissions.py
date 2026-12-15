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
    """Folder list + submissions; downloads return bytes keyed by FileId.

    `fail`:
      None      — both submission routes answer
      "403"     — BOTH routes refuse (the folder really is unreadable)
      "no-list" — only the learner's own route answers (the real student case:
                  the general /submissions/ route 403s, mysubmissions/ works)
      "boom"    — a transport error
    """

    def __init__(self, submissions, fail=None):
        self.submissions = submissions
        self.fail = fail
        self.calls: list[str] = []

    def le(self, org_unit, path):
        return path

    def lp(self, path):
        return path

    def get(self, path):
        p = str(path)
        self.calls.append(p)
        if p.rstrip("/").endswith("/dropbox/folders"):
            return [FOLDER]
        if p.rstrip("/").endswith("/submissions/mysubmissions"):
            if self.fail in ("403", "boom"):
                from sync.d2l import D2LError
                raise D2LError("403 on " + p) if self.fail == "403" else ValueError("network exploded")
            return self.submissions
        if p.rstrip("/").endswith("/submissions"):
            if self.fail == "403":
                from sync.d2l import D2LError
                raise D2LError("403 on " + p)
            if self.fail == "no-list":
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

    body: dict = {}

    def get_raw(self, path):
        fid = str(path).rsplit("/", 1)[-1]
        payload = self.body.get(int(fid)) if fid.isdigit() else None
        return FakeResponse(payload if payload is not None else b"%PDF-1.4 " + fid.encode())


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


def test_a_403_on_the_folder_view_falls_back_to_the_learners_own(engine):
    """What happened to every real folder: the assessor-shaped route 403s for a
    student account, while the learner's own submissions route answers. The
    mirror must use it instead of recording 'no access'."""
    build, db, cid = engine
    client = FakeClient(MARKED_SUBMISSIONS, fail="no-list")
    eng = build(client)
    eng.sync_dropbox(cid, 201424)

    rec = _stored(db, cid)[0]
    assert rec["entity"] == "Nathan Emmanuel Espejo"
    assert rec["files"][0]["FileName"] == "a1.pdf"
    row = db.conn.execute(
        "SELECT submissions_error FROM assignments WHERE course_id=?", (cid,)).fetchone()
    assert row["submissions_error"] is None
    assert any(c.rstrip("/").endswith("/submissions/mysubmissions") for c in client.calls)


def test_a_forbidden_folder_is_recorded_not_guessed(engine):
    """Assignment 02 answers 403 — that is information, not an empty submission."""
    build, db, cid = engine
    eng = build(FakeClient(None, fail="403"))
    eng.sync_dropbox(cid, 201424)

    row = db.conn.execute(
        "SELECT submissions_json, submissions_error, submissions_synced_at FROM assignments"
        " WHERE course_id=?", (cid,)).fetchone()
    assert row["submissions_json"] is None, "a 403 must not fabricate submission data"
    assert row["submissions_error"] == "no access"
    assert row["submissions_synced_at"], "the read attempt has to be stamped"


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
    # within the penalty margin: the lecture must win. With the penalty at 1.0
    # (or the demotion dropped) this order is unchanged by the sort and the
    # assertion fails — the earlier 0.80/0.80 case passed either way.
    out = _demote_submissions([(0.85, mine), (0.80, lecture)], 5)
    assert [r["id"] for _, r in out] == [1, 2]

    # beyond the margin a submission still wins on merit
    out2 = _demote_submissions([(0.95, mine), (0.30, lecture)], 5)
    assert [r["id"] for _, r in out2] == [2, 1]


def test_a_403_never_erases_a_marked_submission(engine):
    """Term close answers 403 on every folder — the score must survive it."""
    build, db, cid = engine
    eng = build(FakeClient(MARKED_SUBMISSIONS))
    eng.sync_dropbox(cid, 201424)
    good = _stored(db, cid)
    assert good and good[0]["score"] == 95.0

    eng2 = build(FakeClient(None, fail="403"))
    eng2.sync_dropbox(cid, 201424)

    row = db.conn.execute(
        "SELECT submissions_json, submissions_error FROM assignments WHERE course_id=?",
        (cid,)).fetchone()
    assert _stored(db, cid) == good, "the mirror must survive a later 403"
    assert row["submissions_error"] == "no access"


def test_a_resubmission_under_the_same_name_is_fetched_again(engine):
    """Same filename, new FileId: keeping the old bytes would silently lie."""
    build, db, cid = engine
    first = [{
        "Entity": {"DisplayName": "Nathan Emmanuel Espejo", "EntityId": 93954,
                   "EntityType": "User", "Active": True},
        "Status": 1, "Feedback": None,
        "Submissions": [{"Id": 101, "SubmittedBy": {"DisplayName": "Nathan Emmanuel Espejo"},
                         "SubmissionDate": "2026-12-01T00:00:00.000Z",
                         "Files": [{"FileId": 11, "FileName": "report.pdf", "Size": 5}]}],
    }]
    eng = build(FakeClient(first))
    eng.client.body = {11: b"OLD!!"}
    eng.sync_dropbox(cid, 201424)
    rec = _stored(db, cid)[0]
    dest = Path(eng.cfg.data_root) / rec["files"][0]["local"]
    assert dest.read_bytes() == b"OLD!!"

    # the student replaces the file: same name, new FileId, new bytes
    second = [dict(first[0], Submissions=[{"Id": 102,
                 "SubmittedBy": {"DisplayName": "Nathan Emmanuel Espejo"},
                 "SubmissionDate": "2026-12-02T00:00:00.000Z",
                 "Files": [{"FileId": 22, "FileName": "report.pdf", "Size": 9}]}])]
    eng2 = build(FakeClient(second))
    eng2.client.body = {22: b"NEW FILE!"}
    eng2.sync_dropbox(cid, 201424)

    rec2 = _stored(db, cid)[0]
    dest2 = Path(eng2.cfg.data_root) / rec2["files"][0]["local"]
    assert dest2.read_bytes() == b"NEW FILE!", "the resubmission must replace the old bytes"
