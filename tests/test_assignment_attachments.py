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
          "DueDate": "2026-12-07T04:59:59.000Z", "Attachments": []}

# What Assignment 03 actually returns: no Attachments, four LinkAttachments.
LINK_FOLDER = dict(FOLDER, LinkAttachments=[
    {"LinkId": 19137, "LinkName": "ECE4436-Assignment-03.pdf",
     "Href": "https://westernu.brightspace.com/d2l/common/dialogs/quickLink/"
             "quickLink.d2l?ou=201424&type=coursefile&fileId=03+Assignments%2fA3%2fbrief.pdf"},
    {"LinkId": 19138, "LinkName": "ECE4436_a3_topo_skeleton.py",
     "Href": "https://westernu.brightspace.com/d2l/common/dialogs/quickLink/"
             "quickLink.d2l?ou=201424&type=coursefile&fileId=03+Assignments%2fA3%2fskel.py"},
    {"LinkId": 19139, "LinkName": "Wireshark docs",
     "Href": "https://www.wireshark.org/docs/"},
])
DETAIL = {"Id": 132065, "Name": "Assignment 03", "IsCategory": False,
          "Attachments": [
              {"FileId": 1, "FileName": "brief.pdf", "Size": 2048},
              {"FileId": 2, "FileName": "skeleton.py", "Size": 512},
          ]}


class FakeClient:
    """Returns the folder list without Attachments; the detail WITH them."""

    def __init__(self, detail=None, raises=False, folders=None):
        self.detail = detail
        self.raises = raises
        self.folders = folders if folders is not None else [FOLDER]

    def le(self, org_unit, path):
        return path

    def lp(self, path):
        return path

    def get(self, path):
        p = str(path)
        if p.rstrip("/").endswith("/dropbox/folders"):
            return self.folders      # the LIST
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


def test_link_attachments_are_downloaded_and_stored(engine, monkeypatch, tmp_path):
    """Assignment 03's four files arrive as LinkAttachments, not Attachments."""
    build, db, cid = engine
    eng = build(FakeClient(folders=[LINK_FOLDER]))
    monkeypatch.setattr(type(eng.cfg), "data_root",
                        property(lambda self: tmp_path), raising=False)

    # the browser-session fetch, without the network
    def fake_fetch(href: str):
        # mirrors the real guard: off-site links are never fetched
        if "brightspace.com" not in href:
            return None
        return b"%PDF-1.4 stub" if "brief" in href else b"print('x')\n"

    monkeypatch.setattr(eng, "_fetch_linked_file", fake_fetch, raising=False)

    eng.sync_dropbox(cid, 201424)

    got = _stored(db, cid)
    names = [a["FileName"] for a in got]
    assert "ECE4436-Assignment-03.pdf" in names
    assert "ECE4436_a3_topo_skeleton.py" in names
    # the external documentation link is kept as a link, never downloaded
    ext = [a for a in got if a["FileName"] == "Wireshark docs"][0]
    assert "local" not in ext and ext["Href"].startswith("https://www.wireshark")
    # the two course files landed on disk with a local path recorded
    local = [a for a in got if a.get("local")]
    assert len(local) == 2, got
    for a in local:
        p = tmp_path / a["local"]   # local is relative to the data root
        assert p.exists() and p.stat().st_size > 0, a["local"]


def test_the_link_fetcher_refuses_off_site_urls(engine):
    """A dropbox link can point anywhere; only the LMS hosts are fetched."""
    build, db, cid = engine
    eng = build(FakeClient())
    assert eng._fetch_linked_file("https://www.wireshark.org/docs/") is None
    # and with no stored session cookies it declines rather than guessing
    assert eng._fetch_linked_file(
        "https://westernu.brightspace.com/d2l/common/dialogs/quickLink/quickLink.d2l") is None
