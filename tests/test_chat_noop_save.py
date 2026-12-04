"""A save that changes nothing must not restamp the conversation.

Reported symptom: "why do lots of chats say just now". Opening a conversation
fetches its tree and the client saves it back; the save handler stamped
`updated_at = datetime('now')` unconditionally, so merely READING a chat moved
it to the top of every device's list as "just now". 22 sessions ended up
sharing one timestamp.

A save now restamps only when the tree or its metadata really changed.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

TREE = {"nodes": [{"id": "n1", "role": "assistant", "content": "hi"},
                  {"id": "n2", "role": "user", "content": "there", "parentId": "n1"}],
        "activeNodeId": "n2"}
STAMP = "2026-11-01 10:00:00"


@pytest.fixture()
def session_db(tmp_path, monkeypatch):
    dbp = tmp_path / "chat.db"
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    conn.executescript((REPO / "schema.sql").read_text())
    sid = conn.execute(
        "INSERT INTO chat_sessions (course_id, title, nodes_json, model, updated_at, rev) "
        "VALUES (NULL,?,?,?,?,0)",
        ("A chat", json.dumps(TREE), "model-a", STAMP),
    ).lastrowid
    conn.commit()
    conn.close()

    from sync.config import Config

    class _Cfg:
        db_path = str(dbp)

    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: _Cfg()))
    return dbp, sid


def _row(dbp, sid):
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT updated_at, rev, title, model FROM chat_sessions WHERE id=?",
                     (sid,)).fetchone()
    conn.close()
    return r


def _tree(dbp, sid):
    from sync.config import Config
    from sync.db import DB
    from api import chat_nodes

    db = DB(Path(Config.load().db_path))
    try:
        return chat_nodes.load_tree(db, sid)
    finally:
        db.close()


def test_saving_back_exactly_what_was_fetched_does_not_restamp(session_db):
    """This is what opening a conversation does."""
    from api.routers.chat import SessionUpdate, put_session

    dbp, sid = session_db
    # First save adopts the legacy blob into rows; that IS a real write.
    put_session(sid, SessionUpdate(nodes=_tree(dbp, sid)["nodes"]))

    def save_back():
        tree = _tree(dbp, sid)
        put_session(sid, SessionUpdate(
            nodes=tree["nodes"],
            activeNodeId=tree.get("activeNodeId"),
            deletedNodeIds=[],
        ))

    # One normalization pass: load_tree rebuilds each parent's `children`, which
    # the legacy blob did not carry, so the first round-trip writes them once.
    save_back()
    before = _row(dbp, sid)
    save_back()
    after = _row(dbp, sid)
    assert after["updated_at"] == before["updated_at"], "reading a chat is not activity"
    assert after["rev"] == before["rev"], "an unchanged tree is not a revision"

    # And it stays settled: this is not a slow leak.
    save_back()
    save_back()
    settled = _row(dbp, sid)
    assert settled["updated_at"] == after["updated_at"]
    assert settled["rev"] == after["rev"]


def test_a_real_change_still_restamps(session_db):
    from api.routers.chat import SessionUpdate, put_session

    dbp, sid = session_db
    before = _row(dbp, sid)
    tree = _tree(dbp, sid)
    tree["nodes"].append({"id": "n3", "role": "user", "content": "new turn",
                          "parentId": "n2"})
    put_session(sid, SessionUpdate(nodes=tree["nodes"], deletedNodeIds=[]))
    after = _row(dbp, sid)
    assert after["updated_at"] != before["updated_at"]
    assert after["rev"] > before["rev"]


def test_a_rename_still_restamps(session_db):
    from api.routers.chat import SessionUpdate, put_session

    dbp, sid = session_db
    before = _row(dbp, sid)
    put_session(sid, SessionUpdate(title="A better title"))
    after = _row(dbp, sid)
    assert after["title"] == "A better title"
    assert after["updated_at"] != before["updated_at"]
    assert after["rev"] > before["rev"]


def test_setting_the_same_title_again_is_not_movement(session_db):
    from api.routers.chat import SessionUpdate, put_session

    dbp, sid = session_db
    before = _row(dbp, sid)
    put_session(sid, SessionUpdate(title=before["title"]))
    after = _row(dbp, sid)
    assert after["updated_at"] == before["updated_at"]
    assert after["rev"] == before["rev"]


def test_switching_branch_is_ui_state_not_movement(session_db):
    """The open branch is per-device; it must not restamp or advance rev."""
    from api.routers.chat import SessionUpdate, put_session

    dbp, sid = session_db
    before = _row(dbp, sid)
    put_session(sid, SessionUpdate(activeNodeId="n1"))
    after = _row(dbp, sid)
    assert after["updated_at"] == before["updated_at"]
    assert after["rev"] == before["rev"]


def test_unchanged_nodes_are_not_rewritten(session_db):
    """The same bug clobbered chat_nodes.updated_at on every save.

    Asserted on the write counts rather than on timestamps: a timestamp compare
    is flaky here because rows are stamped to the second, and the first save of
    an adopted session legitimately writes once. Once the tree round-trips
    cleanly, a save must report zero writes.
    """
    from api import chat_nodes
    from sync.config import Config
    from sync.db import DB

    dbp, sid = session_db
    db = DB(Path(Config.load().db_path))
    try:
        # Settle: the first round-trip of an adopted blob writes `children`.
        for _ in range(3):
            counts = chat_nodes.save_nodes(db, sid, _tree(dbp, sid)["nodes"])
            if not (counts["added"] or counts["updated"] or counts["removed"]):
                break
        copies = [c for _ in range(2)
                  for c in [chat_nodes.save_nodes(db, sid, _tree(dbp, sid)["nodes"])]]
    finally:
        db.close()
    assert all(c["added"] == 0 and c["updated"] == 0 and c["removed"] == 0
               for c in copies), f"an unchanged tree was rewritten: {copies}"
