"""Freshness gating for dropbox attachments and submission files."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent


class FakeRawClient:
    def __init__(self, body=b"%PDF-1.4\nfresh", raise_on_raw=False):
        self.body = body
        self.raise_on_raw = raise_on_raw
        self.raw_calls: list[str] = []

    def le(self, org_unit, path):
        return path

    def get_raw(self, path):
        self.raw_calls.append(str(path))
        if self.raise_on_raw:
            raise AssertionError(f"download not expected: {path}")
        return SimpleNamespace(status_code=200, content=self.body)


@pytest.fixture()
def cfg(tmp_path: Path, db_path: Path):
    from sync.config import Config
    return Config(data_root=tmp_path, db_path=db_path,
                  base_url="https://lms.example")


@pytest.fixture()
def sdb(db_path: Path):
    from sync.db import DB
    d = DB(db_path)
    yield d
    d.close()


@pytest.fixture()
def course(sdb):
    return sdb.get_course_by_code("CS 1100A")


@pytest.fixture()
def build(cfg, sdb):
    from sync.sync import SyncEngine

    def _build(client):
        return SyncEngine(cfg, sdb, client=client)  # type: ignore[arg-type]

    return _build


def _cdir(cfg, course):
    d = cfg.data_root / course["term"] / course["code"].replace(" ", "")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _local(course, rel_in_course):
    return f"{course['term']}/{course['code'].replace(' ', '')}/{rel_in_course}"


# ── attachments ─────────────────────────────────────────────────────────


def test_unchanged_attachment_not_redownloaded(cfg, sdb, course, build):
    cdir = _cdir(cfg, course)
    adir = cdir / "Assignments" / "Assignment 03"
    adir.mkdir(parents=True, exist_ok=True)
    body = b"%PDF-1.4\nbrief"
    (adir / "brief.pdf").write_bytes(body)
    rel = "Assignments/Assignment 03/brief.pdf"
    local = _local(course, rel)
    sdb.record_lms_file(local, 1, len(body), hashlib.sha256(body).hexdigest())

    client = FakeRawClient(raise_on_raw=True)
    eng = build(client)
    atts = [{"FileId": 1, "FileName": "brief.pdf", "Size": len(body)}]
    eng._download_assignment_attachments(course["id"], 555, 132065,
                                         "Assignment 03", atts, cdir)

    assert client.raw_calls == []
    assert atts[0]["local"] == local
    fid = sdb.conn.execute(
        "SELECT id FROM files WHERE path=?", (local,)).fetchone()["id"]
    assert fid


def test_changed_attachment_size_redownloads(cfg, sdb, course, build):
    cdir = _cdir(cfg, course)
    adir = cdir / "Assignments" / "Assignment 03"
    adir.mkdir(parents=True, exist_ok=True)
    old_body = b"%PDF-1.4\nold brief"
    (adir / "brief.pdf").write_bytes(old_body)
    rel = "Assignments/Assignment 03/brief.pdf"
    local = _local(course, rel)
    sdb.upsert_file(course["id"], local, "assignment", "brightspace",
                    hashlib.sha256(old_body).hexdigest(), len(old_body))
    sdb.record_lms_file(local, 1, 9, "oldsha")

    new_body = b"%PDF-1.4\nrevised brief, longer"
    client = FakeRawClient(body=new_body)
    eng = build(client)
    atts = [{"FileId": 1, "FileName": "brief.pdf", "Size": len(new_body)}]
    eng._download_assignment_attachments(course["id"], 555, 132065,
                                         "Assignment 03", atts, cdir)

    assert len(client.raw_calls) == 1
    assert (adir / "brief.pdf").read_bytes() == new_body
    assert eng.stats["files_changed"] == 1
    assert [d["kind"] for d in eng.deltas] == ["file_changed"]
    st = sdb.lms_file_state_full(local)
    assert st["file_id"] == 1 and st["size"] == len(new_body)


def test_removed_attachment_is_marked_missing_not_deleted(cfg, sdb, course, build):
    cdir = _cdir(cfg, course)
    adir = cdir / "Assignments" / "Assignment 03"
    adir.mkdir(parents=True, exist_ok=True)
    body = b"%PDF-1.4\nbrief"
    (adir / "brief.pdf").write_bytes(body)
    rel = "Assignments/Assignment 03/brief.pdf"
    local = _local(course, rel)
    sdb.upsert_file(course["id"], local, "assignment", "brightspace",
                    hashlib.sha256(body).hexdigest(), len(body))
    sdb.upsert_assignment(course["id"], {
        "title": "Assignment 03", "brightspace_folder_id": 132065,
        "attachments_json": json.dumps([
            {"FileId": 1, "FileName": "brief.pdf", "Size": len(body),
             "local": local}])})

    # LMS list for the folder no longer carries the attachment
    folder = {"Id": 132065, "Name": "Assignment 03", "IsCategory": False,
              "DueDate": None, "Attachments": [], "LinkAttachments": []}

    class Client(FakeRawClient):
        def lp(self, path):
            return path

        def get(self, path):
            p = str(path)
            if p.endswith("/dropbox/folders/"):
                return [folder]
            if "/dropbox/folders/" in p and "submissions" not in p:
                return folder
            return []

    eng = build(Client(raise_on_raw=True))
    eng.sync_dropbox(course["id"], 555)

    row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE path=?", (local,)).fetchone()
    assert row["missing_since"] is not None
    assert (adir / "brief.pdf").exists(), "removed attachment must stay on disk"


# ── submission files ────────────────────────────────────────────────────


def test_submission_same_file_id_same_size_not_refetched(cfg, sdb, course, build):
    cdir = _cdir(cfg, course)
    base = cdir / "Assignments" / "Lab 1" / "Submissions" / "me"
    base.mkdir(parents=True, exist_ok=True)
    body = b"%PDF-1.4\nmy submission"
    (base / "lab1.pdf").write_bytes(body)
    rel = "Assignments/Lab 1/Submissions/me/lab1.pdf"
    local = _local(course, rel)
    sdb.record_lms_file(local, 9, len(body), hashlib.sha256(body).hexdigest())

    client = FakeRawClient(raise_on_raw=True)
    eng = build(client)
    out = eng._save_submission_file(course["id"], 555, 1, "Lab 1", cdir,
                                    5, 9, "me", "lab1.pdf",
                                    expected_size=len(body))
    assert out == local
    assert client.raw_calls == []


def test_submission_same_file_id_different_size_refetched(cfg, sdb, course, build):
    cdir = _cdir(cfg, course)
    base = cdir / "Assignments" / "Lab 1" / "Submissions" / "me"
    base.mkdir(parents=True, exist_ok=True)
    old_body = b"%PDF-1.4\nv1"
    (base / "lab1.pdf").write_bytes(old_body)
    rel = "Assignments/Lab 1/Submissions/me/lab1.pdf"
    local = _local(course, rel)
    sdb.upsert_file(course["id"], local, "assignment", "brightspace",
                    hashlib.sha256(old_body).hexdigest(), len(old_body))
    sdb.record_lms_file(local, 9, len(old_body),
                        hashlib.sha256(old_body).hexdigest())

    new_body = b"%PDF-1.4\nresubmitted version two"
    client = FakeRawClient(body=new_body)
    eng = build(client)
    out = eng._save_submission_file(course["id"], 555, 1, "Lab 1", cdir,
                                    5, 9, "me", "lab1.pdf",
                                    expected_size=len(new_body))
    assert out == local
    assert len(client.raw_calls) == 1
    assert (base / "lab1.pdf").read_bytes() == new_body
    assert eng.stats["files_changed"] == 1
