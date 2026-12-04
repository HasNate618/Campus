"""finish_sync must never take the whole run down over one unknown counter.

`sync_runs` records its numbers by turning the caller's kwargs into column
names. Commit ee9a192 added `grade_values_changed` to the engine's stats but no
column to sync_runs, so the UPDATE raised `no such column` at the very end of
every run: the sweep had worked, the ledger said `failed` with 0 courses, the
scheduler retried it three times a day, and each retry rewrote the digest —
which is why the digest carried a 6am timestamp while the slot is 5am.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from sync.config import Config
    from sync.db import DB

    dbp = tmp_path / "harness.db"
    conn = sqlite3.connect(dbp)
    conn.executescript((REPO / "schema.sql").read_text())
    conn.close()

    cfg = Config.load()
    monkeypatch.setattr(cfg, "db_path", dbp, raising=False)
    handle = DB(dbp)
    run_id = handle.conn.execute(
        "INSERT INTO sync_runs (trigger) VALUES ('cron')").lastrowid
    handle.conn.commit()
    yield handle, run_id
    handle.close()


def test_an_unknown_counter_is_dropped_not_fatal(db):
    handle, run_id = db
    handle.finish_sync(run_id, "ok", courses_processed=6, files_new=3,
                       a_counter_that_does_not_exist=9)
    row = handle.conn.execute(
        "SELECT status, courses_processed, files_new FROM sync_runs WHERE id=?",
        (run_id,)).fetchone()
    assert row["status"] == "ok"
    assert row["courses_processed"] == 6, "the counters that DO have columns still land"
    assert row["files_new"] == 3


def test_the_grade_counter_has_a_column(db):
    """The stat the engine actually reports must be recordable."""
    handle, run_id = db
    cols = {r[1] for r in handle.conn.execute("PRAGMA table_info(sync_runs)")}
    assert "grade_values_changed" in cols, (
        "sync.SyncEngine.stats reports grade_values_changed; without a column "
        "every run dies at finish_sync")
    handle.finish_sync(run_id, "ok", grade_values_changed=4)
    assert handle.conn.execute(
        "SELECT grade_values_changed FROM sync_runs WHERE id=?",
        (run_id,)).fetchone()[0] == 4


def test_every_engine_stat_is_a_real_column(db):
    """A new stat must come with a column, or be filtered — never crash a run."""
    handle, _ = db
    cols = {r[1] for r in handle.conn.execute("PRAGMA table_info(sync_runs)")}
    src = (REPO / "sync" / "sync.py").read_text()
    block = re.search(r"self\.stats = \{(.+?)\}", src, re.S).group(1)
    keys = set(re.findall(r'"([a-z_]+)"\s*:', block))
    assert keys, "could not read the engine's stats keys"
    missing = keys - cols
    assert not missing, f"stats with no sync_runs column: {sorted(missing)}"
