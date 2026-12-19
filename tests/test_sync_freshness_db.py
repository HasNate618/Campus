"""DB layer for LMS-metadata freshness and missing-in-LMS flags."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def sdb(db_path: Path):
    from sync.db import DB
    d = DB(db_path)
    yield d
    d.close()


def _course_id(sdb) -> int:
    return sdb.conn.execute("SELECT id FROM courses LIMIT 1").fetchone()["id"]


def _node(sdb, cid, bs_id, title="Week 1", node_type="topic", topic_type="file"):
    return sdb.upsert_content_node(cid, {
        "brightspace_id": bs_id, "node_type": node_type,
        "topic_type": topic_type if node_type == "topic" else None,
        "title": title,
    })


# ── migrations ──────────────────────────────────────────────────────────


def test_schema_has_freshness_columns(sdb):
    node_cols = {r[1] for r in sdb.conn.execute("PRAGMA table_info(content_nodes)")}
    assert {"lms_modified_at", "lms_seen_at", "media_lms_modified_at",
            "missing_since"} <= node_cols
    file_cols = {r[1] for r in sdb.conn.execute("PRAGMA table_info(files)")}
    assert "missing_since" in file_cols
    lms_cols = {r[1] for r in sdb.conn.execute("PRAGMA table_info(lms_files)")}
    assert {"etag", "last_modified"} <= lms_cols


def test_migration_adds_columns_to_legacy_db(tmp_path):
    """A DB created before this change has none of the new columns; opening it
    with DB() must add them without losing rows."""
    from sync.db import DB

    legacy_schema = "\n".join(
        line for line in (REPO / "schema.sql").read_text().splitlines()
        if not any(col in line for col in (
            "lms_modified_at", "lms_seen_at", "media_lms_modified_at",
            "missing_since")))
    p = tmp_path / "legacy.db"
    conn = sqlite3.connect(p)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO courses (id, code, name, term) VALUES (1, 'X', 'X', '2026F')")
    conn.execute(
        "INSERT INTO content_nodes (course_id, brightspace_id, node_type, title)"
        " VALUES (1, 99, 'topic', 'old')")
    conn.commit()
    conn.close()

    d = DB(p)
    try:
        node_cols = {r[1] for r in d.conn.execute("PRAGMA table_info(content_nodes)")}
        assert {"lms_modified_at", "lms_seen_at", "media_lms_modified_at",
                "missing_since"} <= node_cols
        file_cols = {r[1] for r in d.conn.execute("PRAGMA table_info(files)")}
        assert "missing_since" in file_cols
        lms_cols = {r[1] for r in d.conn.execute("PRAGMA table_info(lms_files)")}
        assert {"etag", "last_modified"} <= lms_cols
        row = d.conn.execute("SELECT title, lms_modified_at FROM content_nodes").fetchone()
        assert row["title"] == "old"
        assert row["lms_modified_at"] is None
    finally:
        d.close()


# ── content node freshness state ────────────────────────────────────────


def test_upsert_records_lms_metadata_and_seen(sdb):
    cid = _course_id(sdb)
    nid = sdb.upsert_content_node(cid, {
        "brightspace_id": 500, "node_type": "topic", "topic_type": "file",
        "title": "Slides", "lms_modified_at": "2026-12-03T23:00:09.920Z",
        "lms_seen_at": "2026-12-19 10:00:00",
    })
    st = sdb.content_node_state(cid, 500)
    assert st["id"] == nid
    assert st["lms_modified_at"] == "2026-12-03T23:00:09.920Z"
    assert st["missing_since"] is None


def test_upsert_without_metadata_keeps_previous_lms_modified(sdb):
    cid = _course_id(sdb)
    sdb.upsert_content_node(cid, {
        "brightspace_id": 501, "node_type": "topic", "topic_type": "file",
        "title": "A", "lms_modified_at": "2026-12-03T00:00:00.000Z",
        "lms_seen_at": "2026-12-19 10:00:00",
    })
    # A later walk where the file download failed passes no lms_modified_at:
    # the stored timestamp must survive so the next run retries.
    sdb.upsert_content_node(cid, {
        "brightspace_id": 501, "node_type": "topic", "topic_type": "file",
        "title": "A", "lms_seen_at": "2026-12-20 10:00:00",
    })
    assert sdb.content_node_state(cid, 501)["lms_modified_at"] == "2026-12-03T00:00:00.000Z"


def test_seen_node_clears_missing_since(sdb):
    cid = _course_id(sdb)
    sdb.upsert_content_node(cid, {
        "brightspace_id": 502, "node_type": "topic", "topic_type": "file",
        "title": "A", "lms_seen_at": "2026-12-18 10:00:00",
    })
    sdb.conn.execute(
        "UPDATE content_nodes SET missing_since='2026-12-18 10:00:00' "
        "WHERE course_id=? AND brightspace_id=502", (cid,))
    sdb.conn.commit()
    sdb.upsert_content_node(cid, {
        "brightspace_id": 502, "node_type": "topic", "topic_type": "file",
        "title": "A", "lms_seen_at": "2026-12-19 10:00:00",
    })
    assert sdb.content_node_state(cid, 502)["missing_since"] is None


def test_mark_content_node_fetched_stamps_and_clears_missing(sdb):
    cid = _course_id(sdb)
    sdb.upsert_content_node(cid, {
        "brightspace_id": 503, "node_type": "topic", "topic_type": "file",
        "title": "A", "lms_seen_at": "2026-12-19 10:00:00",
    })
    sdb.conn.execute(
        "UPDATE content_nodes SET missing_since='2026-12-18' WHERE brightspace_id=503")
    sdb.conn.commit()
    sdb.mark_content_node_fetched(cid, 503, "2026-12-19T11:00:00.000Z")
    st = sdb.content_node_state(cid, 503)
    assert st["lms_modified_at"] == "2026-12-19T11:00:00.000Z"
    assert st["missing_since"] is None


def test_mark_content_node_media_synced(sdb):
    cid = _course_id(sdb)
    nid = _node(sdb, cid, 504, title="Module", node_type="module", topic_type=None)
    sdb.mark_content_node_media_synced(nid, "2026-11-21T22:41:36.633Z")
    row = sdb.conn.execute(
        "SELECT media_lms_modified_at FROM content_nodes WHERE id=?", (nid,)).fetchone()
    assert row["media_lms_modified_at"] == "2026-11-21T22:41:36.633Z"


# ── missing propagation ─────────────────────────────────────────────────


def test_mark_missing_skips_never_seen_and_unseen_ids(sdb):
    cid = _course_id(sdb)
    sdb.upsert_content_node(cid, {
        "brightspace_id": 10, "node_type": "module", "title": "Still here",
        "lms_seen_at": "2026-12-19 10:00:00"})
    sdb.upsert_content_node(cid, {
        "brightspace_id": 11, "node_type": "topic", "topic_type": "file",
        "title": "Gone", "lms_seen_at": "2026-12-19 10:00:00"})
    # synthetic module-media node: never seen in the LMS tree walk
    synth = sdb.upsert_content_node(cid, {
        "brightspace_id": 111, "parent_brightspace_id": 10, "node_type": "topic",
        "topic_type": "file", "title": "Unit 1.pdf"})
    n = sdb.mark_missing_content_nodes(cid, {10}, "2026-12-19 11:00:00")
    assert n == 1
    assert sdb.content_node_state(cid, 11)["missing_since"] == "2026-12-19 11:00:00"
    assert sdb.content_node_state(cid, 10)["missing_since"] is None
    # synthetic node has no lms_seen_at -> untouched by the tree reconciliation
    assert sdb.content_node_state(cid, 111)["missing_since"] is None
    assert synth


def test_missing_module_cascades_to_children(sdb):
    cid = _course_id(sdb)
    sdb.upsert_content_node(cid, {
        "brightspace_id": 20, "node_type": "module", "title": "Gone module",
        "lms_seen_at": "2026-12-19 10:00:00"})
    sdb.upsert_content_node(cid, {
        "brightspace_id": 21, "parent_brightspace_id": 20, "node_type": "topic",
        "topic_type": "file", "title": "Child", "lms_seen_at": "2026-12-19 10:00:00"})
    sdb.upsert_content_node(cid, {
        "brightspace_id": 211, "parent_brightspace_id": 20, "node_type": "topic",
        "topic_type": "file", "title": "Synthetic child"})
    sdb.mark_missing_content_nodes(cid, set(), "2026-12-19 11:00:00")
    for bs in (20, 21, 211):
        assert sdb.content_node_state(cid, bs)["missing_since"] == "2026-12-19 11:00:00", bs


def test_file_missing_follows_its_nodes(sdb):
    cid = _course_id(sdb)
    nid = sdb.upsert_content_node(cid, {
        "brightspace_id": 30, "node_type": "topic", "topic_type": "file",
        "title": "Slides", "lms_seen_at": "2026-12-19 10:00:00"})
    fid, _, _ = sdb.upsert_file(cid, "2026F/X/content/Slides.html", "other",
                                "brightspace", "abc", 10, nid)
    sdb.conn.execute(
        "UPDATE content_nodes SET missing_since='2026-12-19 11:00:00' WHERE id=?", (nid,))
    sdb.conn.commit()
    sdb.refresh_file_missing_flags(cid, "2026-12-19 11:00:00")
    row = sdb.conn.execute("SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()
    assert row["missing_since"] == "2026-12-19 11:00:00"
    # Reappearing node clears the flag on the next refresh.
    sdb.conn.execute("UPDATE content_nodes SET missing_since=NULL WHERE id=?", (nid,))
    sdb.conn.commit()
    sdb.refresh_file_missing_flags(cid, "2026-12-19 12:00:00")
    row = sdb.conn.execute("SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()
    assert row["missing_since"] is None


def test_file_with_any_current_topic_is_not_missing(sdb):
    cid = _course_id(sdb)
    n_gone = sdb.upsert_content_node(cid, {
        "brightspace_id": 40, "node_type": "topic", "topic_type": "file",
        "title": "Old module", "lms_seen_at": "2026-12-19 10:00:00"})
    n_here = sdb.upsert_content_node(cid, {
        "brightspace_id": 41, "node_type": "topic", "topic_type": "file",
        "title": "New module", "lms_seen_at": "2026-12-19 10:00:00"})
    fid, _, _ = sdb.upsert_file(cid, "2026F/X/content/Units/u.pdf", "slide",
                                "brightspace", "abc", 10, n_gone)
    sdb.link_file_topic(fid, n_here)
    sdb.conn.execute("UPDATE content_nodes SET missing_since='2026-12-19' WHERE id=?", (n_gone,))
    sdb.conn.commit()
    sdb.refresh_file_missing_flags(cid, "2026-12-19 11:00:00")
    row = sdb.conn.execute("SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()
    assert row["missing_since"] is None


def test_set_file_missing_by_path(sdb):
    cid = _course_id(sdb)
    sdb.upsert_file(cid, "2026F/X/content/Units/gone.pdf", "slide",
                    "brightspace", "abc", 10)
    sdb.set_file_missing_by_path("2026F/X/content/Units/gone.pdf", True, "2026-12-19")
    row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE path=?",
        ("2026F/X/content/Units/gone.pdf",)).fetchone()
    assert row["missing_since"] == "2026-12-19"
    sdb.set_file_missing_by_path("2026F/X/content/Units/gone.pdf", False, "2026-12-20")
    row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE path=?",
        ("2026F/X/content/Units/gone.pdf",)).fetchone()
    assert row["missing_since"] is None


def test_update_file_meta_does_not_reset_processed(sdb):
    cid = _course_id(sdb)
    fid, _, _ = sdb.upsert_file(cid, "2026F/X/content/Slides.html", "other",
                                "brightspace", "old", 3146)
    sdb.mark_processed(fid)
    sdb.update_file_meta("2026F/X/content/Slides.html", "new", 2419)
    row = sdb.conn.execute(
        "SELECT sha256, size, processed FROM files WHERE id=?", (fid,)).fetchone()
    assert row["sha256"] == "new" and row["size"] == 2419
    assert row["processed"] == 1


# ── lms_files validators ────────────────────────────────────────────────


def test_record_and_read_lms_file_validators(sdb):
    sdb.record_lms_file("2026F/X/content/Units/u.pdf", None, 100, "sha",
                        etag='"abc"', last_modified="Thu, 22 Oct 2026 14:16:43 GMT")
    st = sdb.lms_file_state_full("2026F/X/content/Units/u.pdf")
    assert st["etag"] == '"abc"'
    assert st["last_modified"] == "Thu, 22 Oct 2026 14:16:43 GMT"
    assert st["size"] == 100
    # rewrite with new validators
    sdb.record_lms_file("2026F/X/content/Units/u.pdf", None, 120, "sha2",
                        etag='"def"', last_modified="Fri, 23 Oct 2026 00:00:00 GMT")
    st = sdb.lms_file_state_full("2026F/X/content/Units/u.pdf")
    assert st["etag"] == '"def"' and st["size"] == 120 and st["sha256"] == "sha2"


def test_lms_file_state_two_tuple_contract_preserved(sdb):
    """_sync_submission_file unpacks (file_id, size) positionally."""
    sdb.record_lms_file("Assignments/A/Submissions/me/a.pdf", 77, 2048, "sha")
    fid, size = sdb.lms_file_state("Assignments/A/Submissions/me/a.pdf")
    assert (fid, size) == (77, 2048)
