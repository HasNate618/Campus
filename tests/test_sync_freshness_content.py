"""Content-walk freshness and missing-in-LMS marking."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent

T1 = "2026-09-02T14:15:00.000Z"
T2 = "2026-12-03T23:00:09.920Z"


class FakeClient:
    def __init__(self, root=None, structures=None, files=None, fail_raw=None,
                 fail_structure=None):
        self.root = root if root is not None else [
            {"Id": 1, "Title": "Week 1", "Type": 0, "LastModifiedDate": T1}]
        self.structures = structures if structures is not None else {
            1: [{"Id": 100, "Title": "Slides", "Type": 1, "TopicType": 1,
                 "LastModifiedDate": T1}],
        }
        self.files = files if files is not None else {
            100: b"%PDF-1.4\nversion one"}
        self.names = {100: "slides.pdf", 200: "new-notes.pdf"}
        self.fail_raw = fail_raw or set()
        self.fail_structure = fail_structure or set()
        self.downloads: list[int] = []

    def le(self, org_unit, path):
        return path

    def get(self, path):
        if path == "/content/root/":
            return self.root
        m = re.match(r"/content/modules/(\d+)/structure/", path)
        if m:
            mid = int(m.group(1))
            if mid in self.fail_structure:
                raise RuntimeError("structure failed")
            return self.structures.get(mid, [])
        return []

    def get_raw(self, path):
        m = re.match(r"/content/topics/(\d+)/file", path)
        if not m:
            raise AssertionError(f"unexpected raw get {path}")
        tid = int(m.group(1))
        self.downloads.append(tid)
        if tid in self.fail_raw:
            from sync.d2l import D2LError
            raise D2LError("403")
        name = self.names.get(tid, f"topic{tid}.pdf")
        return SimpleNamespace(content=self.files[tid],
                               headers={"content-disposition": f'attachment; filename="{name}"'})


@pytest.fixture()
def cfg(tmp_path: Path, db_path: Path):
    from sync.config import Config
    return Config(data_root=tmp_path, db_path=db_path)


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
def engine(cfg, sdb):
    from sync.sync import SyncEngine
    holder = {}

    def build(client):
        eng = SyncEngine(cfg, sdb, client=client)  # type: ignore[arg-type]
        holder["eng"] = eng
        return eng

    yield build


def _coursedir(cfg, course):
    d = cfg.data_root / course["term"] / course["code"].replace(" ", "")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _run(config, sdb, course, client):
    from sync.sync import SyncEngine
    eng = SyncEngine(config, sdb, client=client)  # type: ignore[arg-type]
    eng.sync_content(course["id"], 555, _coursedir(config, course))
    return eng


# ── freshness gating ────────────────────────────────────────────────────


def test_unchanged_timestamp_and_local_file_skips_download(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    assert client.downloads == [100]
    # second walk: same LastModifiedDate, file on disk
    _run(cfg, sdb, course, client)
    assert client.downloads == [100], "unchanged topic must not be re-downloaded"


def test_missing_metadata_field_still_fetches_once_then_gates(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    st = sdb.content_node_state(course["id"], 100)
    assert st["lms_modified_at"] == T1


def test_changed_timestamp_redownloads_and_resets_processed(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    row = sdb.conn.execute(
        "SELECT id, path FROM files WHERE path LIKE '%slides.pdf'").fetchone()
    sdb.mark_processed(row["id"])
    client.structures[1][0]["LastModifiedDate"] = T2
    client.files[100] = b"%PDF-1.4\nversion two!"
    eng = _run(cfg, sdb, course, client)
    assert client.downloads == [100, 100]
    disk = Path(cfg.data_root) / row["path"]
    assert b"version two" in disk.read_bytes()
    after = sdb.conn.execute(
        "SELECT processed, sha256, size FROM files WHERE id=?", (row["id"],)).fetchone()
    assert after["processed"] == 0
    assert after["size"] == len(b"%PDF-1.4\nversion two!")
    assert eng.stats["files_changed"] == 1
    assert [d["kind"] for d in eng.deltas] == ["file_changed"]
    assert sdb.content_node_state(course["id"], 100)["lms_modified_at"] == T2


def test_null_lms_timestamp_falls_back_to_fetch_and_sha_compare(cfg, sdb, course):
    client = FakeClient()
    client.structures[1][0]["LastModifiedDate"] = None
    _run(cfg, sdb, course, client)
    _run(cfg, sdb, course, client)
    assert client.downloads == [100, 100], "null timestamp must keep re-checking"
    # identical bytes -> no change recorded
    assert sdb.conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE path LIKE '%slides.pdf'").fetchone()["n"] == 1


def test_failed_download_does_not_advance_timestamp(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    client.structures[1][0]["LastModifiedDate"] = T2
    client.fail_raw = {100}
    _run(cfg, sdb, course, client)
    assert sdb.content_node_state(course["id"], 100)["lms_modified_at"] == T1
    client.fail_raw = set()
    client.files[100] = b"%PDF-1.4\nnow it works"
    _run(cfg, sdb, course, client)
    assert sdb.content_node_state(course["id"], 100)["lms_modified_at"] == T2
    row = sdb.conn.execute("SELECT size FROM files WHERE path LIKE '%slides.pdf'").fetchone()
    assert row["size"] == len(b"%PDF-1.4\nnow it works")


def test_local_file_missing_is_refetched_even_when_timestamp_matches(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    row = sdb.conn.execute("SELECT path FROM files WHERE path LIKE '%slides.pdf'").fetchone()
    (Path(cfg.data_root) / row["path"]).unlink()
    _run(cfg, sdb, course, client)
    assert client.downloads == [100, 100]
    assert (Path(cfg.data_root) / row["path"]).exists()


# ── missing marking ─────────────────────────────────────────────────────


def test_node_absent_from_clean_walk_is_marked_missing(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    fid = sdb.conn.execute(
        "SELECT id FROM files WHERE path LIKE '%slides.pdf'").fetchone()["id"]

    # walk now lists a different topic: 100 is gone, 200 is new
    client.structures[1] = [
        {"Id": 200, "Title": "New notes", "Type": 1, "TopicType": 1,
         "LastModifiedDate": T2}]
    client.files[200] = b"%PDF-1.4\nnew"
    _run(cfg, sdb, course, client)

    st = sdb.content_node_state(course["id"], 100)
    assert st["missing_since"] is not None
    assert sdb.content_node_state(course["id"], 200)["missing_since"] is None
    f = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()
    assert f["missing_since"] is not None
    # file stays on disk and in the DB (nothing deleted)
    assert Path(cfg.data_root).rglob("slides.pdf")
    assert sdb.conn.execute("SELECT COUNT(*) AS n FROM files WHERE id=?", (fid,)).fetchone()["n"] == 1


def test_reappearing_node_clears_missing(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    client.structures[1] = []
    _run(cfg, sdb, course, client)
    assert sdb.content_node_state(course["id"], 100)["missing_since"] is not None
    # back again (unchanged timestamp -> no download needed)
    client.structures[1] = [{"Id": 100, "Title": "Slides", "Type": 1,
                             "TopicType": 1, "LastModifiedDate": T1}]
    _run(cfg, sdb, course, client)
    assert sdb.content_node_state(course["id"], 100)["missing_since"] is None


def test_incomplete_walk_never_marks_missing(cfg, sdb, course):
    client = FakeClient()
    _run(cfg, sdb, course, client)
    # the module's structure fetch fails -> we do not know what's inside
    client.fail_structure = {1}
    eng = _run(cfg, sdb, course, client)
    assert eng.content_failures, "failure must be recorded"
    assert sdb.content_node_state(course["id"], 100)["missing_since"] is None
    fid = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE path LIKE '%slides.pdf'").fetchone()
    assert fid["missing_since"] is None


def test_missing_module_cascades_to_its_topics(cfg, sdb, course):
    client = FakeClient(root=[
        {"Id": 1, "Title": "Week 1", "Type": 0, "LastModifiedDate": T1},
        {"Id": 2, "Title": "Week 2", "Type": 0, "LastModifiedDate": T1},
    ], structures={
        1: [{"Id": 100, "Title": "Slides", "Type": 1, "TopicType": 1,
             "LastModifiedDate": T1}],
        2: [{"Id": 200, "Title": "Notes", "Type": 1, "TopicType": 1,
             "LastModifiedDate": T1}],
    }, files={100: b"%PDF-1.4\na", 200: b"%PDF-1.4\nb"})
    _run(cfg, sdb, course, client)
    # module 2 removed from the tree
    client.root = [{"Id": 1, "Title": "Week 1", "Type": 0,
                    "LastModifiedDate": T1}]
    _run(cfg, sdb, course, client)
    for bs in (2, 200):
        assert sdb.content_node_state(course["id"], bs)["missing_since"] is not None, bs
    assert sdb.content_node_state(course["id"], 1)["missing_since"] is None
    assert sdb.content_node_state(course["id"], 100)["missing_since"] is None
