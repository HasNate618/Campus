"""A dropbox folder's attachments must not depend on the LIST carrying them.

ECE 4436A's Assignment 03 shows four attachments in OWL and Campus stored none,
while eight other folders in the same account synced theirs. Two ways that
happens, and the code now survives both:

- the folder list omits `Attachments` although the folder's own resource has
  them, so the folder detail is asked for;
- a read that fails must not overwrite attachments already on the row (the
  UPDATE stores COALESCE(?, attachments_json), and a "known empty" read stores
  [] so it is distinguishable from "could not read").
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

FOLDER = {"Id": 132065, "Name": "Assignment 03", "IsCategory": False,
          "DueDate": "2026-12-07T04:59:59.000Z"}
DETAIL = {"Id": 132065, "Name": "Assignment 03", "IsCategory": False,
          "Attachments": [
              {"FileId": 1, "FileName": "brief.pdf", "Size": 2048},
              {"FileId": 2, "FileName": "skeleton.py", "Size": 512},
          ]}


class FakeClient:
    """Returns the folder list without Attachments; the detail WITH them."""

    def __init__(self, detail=None, raises=False):
        self.detail = detail
        self.raises = raises

    def le(self, org_unit, path):
        return path

    def lp(self, path):
        return path

    def get(self, path):
        p = str(path)
        if p.rstrip("/").endswith("/dropbox/folders"):
            return [FOLDER]          # the LIST, which omits Attachments
        if "/dropbox/folders/" in p:
            if self.raises:
                raise RuntimeError("boom")
            return self.detail        # the folder's own resource
        return []

    def get_raw(self, path):
        raise RuntimeError("no download in this test")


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
        "SELECT attachments_json FROM assignments WHERE course_id=?", (cid,)).fetchone()
    if row is None:
        return "no row"
    return json.loads(row[0]) if row[0] else row[0]


def test_detail_fetch_recovers_attachments_the_list_omitted(engine, monkeypatch):
    build, db, cid = engine
    eng = build(FakeClient(detail=DETAIL))
    # no real downloads: the attachment LIST is what this test is about
    monkeypatch.setattr(eng, "_download_assignment_attachments",
                        lambda *a, **k: None, raising=False)
    monkeypatch.setattr(type(eng.cfg), "data_root",
                        property(lambda self: Path("/tmp")), raising=False)
    eng.sync_dropbox(cid, 201424)
    got = _stored(db, cid)
    assert isinstance(got, list) and len(got) == 2, got
    assert [a["FileName"] for a in got] == ["brief.pdf", "skeleton.py"]


def test_a_failed_read_does_not_erase_stored_attachments(engine):
    from sync import db as dbmod

    build, db, cid = engine
    # a good row first
    db.upsert_assignment(cid, {"title": "Assignment 03",
                               "brightspace_folder_id": 132065,
                               "attachments_json": json.dumps([{"FileId": 1, "FileName": "keep.pdf"}])})
    assert len(_stored(db, cid)) == 1

    # now a read that returned nothing at all (None = "could not read")
    db.upsert_assignment(cid, {"title": "Assignment 03",
                               "brightspace_folder_id": 132065,
                               "attachments_json": None})
    got = _stored(db, cid)
    assert got and got[0]["FileName"] == "keep.pdf", "unknown must not clobber"


def test_a_known_empty_read_clears_them(engine):
    build, db, cid = engine
    db.upsert_assignment(cid, {"title": "Assignment 03",
                               "brightspace_folder_id": 132065,
                               "attachments_json": json.dumps([{"FileId": 1, "FileName": "gone.pdf"}])})
    db.upsert_assignment(cid, {"title": "Assignment 03",
                               "brightspace_folder_id": 132065,
                               "attachments_json": "[]"})
    assert _stored(db, cid) == [], "an explicit empty read removes them"
