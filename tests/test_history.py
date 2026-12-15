"""Prompt-prefix cache mechanics.

An upstream gateway caches the longest shared PREFIX of a request. Everything
before the new turn must therefore be byte-identical to what was sent last turn:
the system prompt must not carry per-turn content, the transcript must replay
the exact bytes each turn sent (not a re-serialized rebuild), and budget cuts
must be batched so the cleared frontier does not move every turn.
"""

from __future__ import annotations

import datetime
import json

import pytest


def _cfg(tmp_path):
    class Cfg:
        llm_model = "test-model"
        llm_max_tokens = 0
        llm_request_timeout_s = 30
        llm_tool_choice = None
        data_root = tmp_path
        llm_api_key = ""
        llm_url = "http://example.invalid/v1"
        term_dates: dict = {}
        timezone = "UTC"
        institution = "Test U"
        terminal_enabled = False

        def llm_endpoints(self):
            return [self.llm_url]

    return Cfg()


def _session(db, sid=1):
    db.conn.execute(
        "INSERT OR IGNORE INTO chat_sessions (id, title, nodes_json) VALUES (?,?,?)",
        (sid, "t", "{}"))
    db.conn.commit()


# --- the system prompt holds nothing that changes per turn -------------------

def test_system_prompt_carries_no_clock(db_path, tmp_path, monkeypatch):
    from agent import context as ctx
    from sync.db import DB

    db = DB(str(db_path))
    cfg = _cfg(tmp_path)
    seen: list[datetime.datetime] = []

    def fake_now(_cfg):
        t = datetime.datetime(2026, 12, 14, 9, 0 if not seen else 30,
                              tzinfo=datetime.timezone.utc)
        seen.append(t)
        return t

    monkeypatch.setattr(ctx, "_now", fake_now)
    first = ctx.build_system_prompt(cfg, db)
    second = ctx.build_system_prompt(cfg, db)
    db.close()

    assert "CURRENT TIME" not in first
    assert first == second, "a minute passing must not change the system prompt"


def test_turn_context_carries_the_clock(db_path, tmp_path):
    from agent.context import build_turn_context
    from sync.db import DB

    db = DB(str(db_path))
    block = build_turn_context(_cfg(tmp_path), db)
    db.close()
    assert "CURRENT TIME" in block
    assert "TURN CONTEXT" in block


def test_system_message_is_identical_across_turns(db_path, tmp_path, monkeypatch):
    from agent import chat as chat_mod
    from sync.db import DB

    cfg = _cfg(tmp_path)
    db = DB(str(db_path))
    seen: list[list[dict]] = []

    def fake_model_call(cfg, messages, model=None, **kwargs):
        seen.append([dict(m) for m in messages])
        return {"role": "assistant", "content": "ok"}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)

    import time as _time
    chat_mod.run_turn(cfg, db, "first", verbose=False)
    _time.sleep(0.01)
    chat_mod.run_turn(cfg, db, "second", verbose=False)
    db.close()

    assert seen[0][0]["role"] == "system"
    assert seen[0][0]["content"] == seen[1][0]["content"], \
        "the system message must be byte-identical turn to turn"


# --- the wire record ---------------------------------------------------------

def test_run_turn_records_the_exact_turn_messages(db_path, tmp_path, monkeypatch):
    from agent import chat as chat_mod
    from agent.history import load_turn_wire
    from sync.db import DB

    cfg = _cfg(tmp_path)
    db = DB(str(db_path))
    _session(db)

    def fake_model_call(cfg, messages, model=None, **kwargs):
        return {"role": "assistant", "content": "the answer"}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)

    chat_mod.run_turn(cfg, db, "what is due?", chat_session_id=1, turn_node_id="u1",
                      turn_assistant_id="a1", verbose=False)
    stored = load_turn_wire(db, 1, "u1", "a1")
    db.close()

    assert stored is not None
    assert stored[0]["role"] == "user"
    assert stored[0]["content"].startswith("what is due?")
    assert "CURRENT TIME" in stored[0]["content"]
    assert stored[-1] == {"role": "assistant", "content": "the answer"}


def test_stored_slice_replaces_the_client_reconstruction(db_path):
    from agent.history import apply_wire_slices, store_turn_wire
    from sync.db import DB

    db = DB(str(db_path))
    _session(db)
    # What the server actually put on the wire: provider call id, python-style
    # JSON spacing, narration + reasoning on the tool-calling message.
    stored = [
        {"role": "user", "content": "q\n\nTURN CONTEXT (recomputed each turn)"},
        {"role": "assistant", "content": "let me look",
         "reasoning_content": "thinking...",
         "tool_calls": [{"id": "call_abc", "type": "function",
                         "function": {"name": "content_read_file",
                                      "arguments": '{"path": "a.md"}'}}]},
        {"role": "tool", "tool_call_id": "call_abc",
         "content": '{"text": "hi", "sources": [{"id": 1}]}'},
        {"role": "assistant", "content": "done"},
    ]
    store_turn_wire(db, 1, "u1", "a1", stored)

    # What the client rebuilds from the tree: a different call id, no reasoning,
    # no narration, JS-style JSON, and the user text without the turn block.
    client = [
        {"role": "user", "content": "q", "nodeId": "u1"},
        {"role": "assistant", "content": "", "nodeId": "a1",
         "tool_calls": [{"id": "call_t1", "type": "function",
                         "function": {"name": "content_read_file",
                                      "arguments": '{"path":"a.md"}'}}]},
        {"role": "tool", "tool_call_id": "call_t1",
         "content": '{"text":"hi","sources":[{"id":1}]}'},
        {"role": "assistant", "content": "done", "nodeId": "a1"},
    ]
    prepared = apply_wire_slices(db, 1, client)
    out = prepared.messages
    db.close()

    assert out == stored
    assert prepared.last_recorded is True, "a recorded turn needs no reasoning patch"


def test_a_turn_without_a_record_falls_back_and_drops_the_node_tag(db_path):
    from agent.history import apply_wire_slices
    from sync.db import DB

    db = DB(str(db_path))
    _session(db)
    client = [
        {"role": "user", "content": "old question", "nodeId": "u-old"},
        {"role": "assistant", "content": "old answer", "nodeId": "a-old"},
    ]
    prepared = apply_wire_slices(db, 1, client)
    out = prepared.messages
    db.close()

    assert out == [{"role": "user", "content": "old question"},
                   {"role": "assistant", "content": "old answer"}]
    assert prepared.last_recorded is False


# --- budget enforcement (moved from chatHistory.ts) --------------------------

def _turn(i: int, result_chars: int, tool_count: int = 1, args: dict | None = None):
    msgs = [{"role": "user", "content": f"q{i}"}]
    calls = []
    for k in range(tool_count):
        cid = f"call_{i}_{k}"
        calls.append({"id": cid, "type": "function",
                      "function": {"name": "content_read_file",
                                   "arguments": json.dumps(args or {"path": f"f{i}.md"})}})
        msgs.append({"role": "tool", "tool_call_id": cid,
                     "content": "x" * result_chars})
    msgs.insert(1, {"role": "assistant", "content": "", "tool_calls": calls})
    msgs.append({"role": "assistant", "content": f"answer {i}"})
    return msgs


def _chars(msgs) -> int:
    n = 0
    for m in msgs:
        c = m.get("content") or ""
        n += len(c) if isinstance(c, str) else len(json.dumps(c))
        for tc in m.get("tool_calls") or []:
            n += len(tc["function"]["arguments"])
    return n


def test_masking_replaces_arguments_with_a_short_honest_note():
    from agent.history import enforce_budget

    big = "z" * 500
    msgs = []
    for i in range(4):
        msgs.extend(_turn(i, 4_000, args={"path": f"f{i}", "content": big}))
    out = enforce_budget(msgs, 9_000, keep_recent=1)

    placeholders = [m for m in out
                    if m["role"] == "tool" and m["content"].startswith("[tool result cleared")]
    assert placeholders, "older results should be cleared"
    for p in placeholders:
        assert len(p["content"]) < 300
        assert "z" * 100 not in p["content"], "the long argument must not be embedded"
    assert _chars(out) <= 9_000


def test_arguments_count_so_turns_drop_when_masking_runs_out():
    from agent.history import enforce_budget

    big = {"path": "f", "content": "z" * 300_000}
    msgs = []
    for i in range(4):
        msgs.extend(_turn(i, 2, args=big))
    out = enforce_budget(msgs, 700_000)

    assert _chars(out) <= 700_000
    assert out[-1]["content"] == "answer 3", "the newest turn survives"


def test_the_whole_payload_is_budgeted():
    from agent.history import enforce_budget

    msgs = []
    for i in range(40):
        msgs.extend(_turn(i, 2_000))
    out = enforce_budget(msgs, 30_000, keep_recent=3)

    assert _chars(out) <= 30_000
    assert out[0]["role"] == "user", "never start the wire with a tool message"
    assert out[-1]["content"] == "answer 39"


def test_the_newest_results_survive_masking():
    from agent.history import enforce_budget

    out = enforce_budget(_turn(0, 5_000, 4), 12_000, keep_recent=2)
    tools = [m for m in out if m["role"] == "tool"]
    assert len(tools[-1]["content"]) == 5_000, "newest stays whole"
    assert tools[0]["content"].startswith("[tool result cleared")


def test_masking_is_batched_so_the_prefix_stays_put():
    """One more small turn must not move the cleared frontier (and with it the
    point where the prompt prefix diverges from last turn's request)."""
    from agent.history import enforce_budget

    msgs = []
    for i in range(30):
        msgs.extend(_turn(i, 2_000))
    budget = 30_000
    first = enforce_budget(msgs, budget)

    grown = list(msgs) + _turn(30, 100)
    second = enforce_budget(grown, budget)

    # every message the first pass kept (except the last turn, which the second
    # pass now holds back from clearing) is unchanged in the second
    n = len(first) - 3
    assert first[:n] == second[:n], "the masked prefix must not be re-cut"


def test_enforce_budget_is_deterministic():
    from agent.history import enforce_budget

    msgs = []
    for i in range(20):
        msgs.extend(_turn(i, 3_000))
    a = enforce_budget(msgs, 40_000)
    b = enforce_budget(msgs, 40_000)
    assert a == b


# --- end to end: turn two replays turn one byte for byte --------------------

def test_turn_two_replays_turn_one_exactly(db_path, tmp_path, monkeypatch):
    """The core property: what turn 2 sends as history is byte-identical to what
    turn 1 sent (a provider id, narration and reasoning on the tool-calling
    message, python-style JSON in the tool result — none of which the client's
    tree reconstruction can reproduce)."""
    from agent import chat as chat_mod
    from agent.history import apply_wire_slices, load_turn_wire
    from sync.db import DB

    cfg = _cfg(tmp_path)
    db = DB(str(db_path))
    _session(db)
    calls = {"n": 0}
    seen: list[list[dict]] = []

    def fake_model_call(cfg, messages, model=None, **kwargs):
        seen.append([dict(m) for m in messages])
        calls["n"] += 1
        if calls["n"] == 1:
            return {"role": "assistant", "content": "let me look",
                    "reasoning_content": "hmm",
                    "tool_calls": [{"id": "call_prov_1", "type": "function",
                                    "function": {"name": "nope",
                                                 "arguments": '{"x": 1}'}}]}, None
        return {"role": "assistant", "content": "done"}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)
    chat_mod.run_turn(cfg, db, "q1", chat_session_id=1, turn_node_id="u1",
                      turn_assistant_id="a1", verbose=False)

    stored = load_turn_wire(db, 1, "u1", "a1")
    assert stored is not None
    assert stored[1]["tool_calls"][0]["id"] == "call_prov_1", "provider id kept"
    assert stored[2]["content"].startswith('{"error"'), "exact tool-result text"
    assert stored[-1]["content"] == "done"

    # What the client would rebuild from the tree: synthetic call id, no
    # reasoning, re-serialized result, plain user text.
    client = [
        {"role": "user", "content": "q1", "nodeId": "u1"},
        {"role": "assistant", "content": "", "nodeId": "a1",
         "tool_calls": [{"id": "call_t1", "type": "function",
                         "function": {"name": "nope", "arguments": '{"x":1}'}}]},
        {"role": "tool", "tool_call_id": "call_t1",
         "content": '{"error":"unknown tool: nope"}'},
        {"role": "assistant", "content": "done", "nodeId": "a1"},
    ]
    history = apply_wire_slices(db, 1, client).messages
    assert history == stored

    calls["n"] = 10  # make the next run_turn answer straight away
    chat_mod.run_turn(cfg, db, "q2", history=history, chat_session_id=2,
                      turn_node_id="u2", verbose=False)
    request = seen[-1]
    assert request[0]["role"] == "system"
    assert request[1:1 + len(stored)] == stored, \
        "turn 1's messages must be replayed unchanged ahead of turn 2"


def test_the_final_message_carries_reasoning_content(db_path, tmp_path, monkeypatch):
    from agent import chat as chat_mod
    from agent.history import load_turn_wire
    from sync.db import DB

    cfg = _cfg(tmp_path)
    db = DB(str(db_path))
    _session(db)

    def fake_model_call(cfg, messages, model=None, **kwargs):
        return {"role": "assistant", "content": "hi", "reasoning": "thought",
                "reasoning_content": "thought"}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)
    chat_mod.run_turn(cfg, db, "q", chat_session_id=1, turn_node_id="u1",
                      turn_assistant_id="a1", verbose=False)
    stored = load_turn_wire(db, 1, "u1", "a1")
    db.close()
    assert stored[-1]["reasoning_content"] == "thought"


def test_the_iteration_limit_turn_ends_on_an_assistant_message(db_path, tmp_path,
                                                               monkeypatch):
    from agent import chat as chat_mod
    from agent.history import load_turn_wire
    from sync.db import DB

    cfg = _cfg(tmp_path)
    db = DB(str(db_path))
    _session(db)
    monkeypatch.setattr(chat_mod, "MAX_ITERATIONS", 1)

    def fake_model_call(cfg, messages, model=None, **kwargs):
        return {"role": "assistant", "content": "",
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "nope", "arguments": "{}"}}]}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)
    chat_mod.run_turn(cfg, db, "q", chat_session_id=1, turn_node_id="u1",
                      turn_assistant_id="a1", verbose=False)
    stored = load_turn_wire(db, 1, "u1", "a1")
    db.close()
    assert stored[-1]["role"] == "assistant"
    assert stored[-1]["content"].startswith("(stopped:")


def test_inject_reasoning_does_not_overwrite_a_recorded_message():
    from api.routers.chat import _inject_reasoning, _reasoning_cache

    key = ("deepseek-test-key", "branch")
    _reasoning_cache[key] = "cached thought"
    # unrecorded turn: the last assistant message has no reasoning, it is filled
    legacy = [{"role": "user", "content": "q"},
              {"role": "assistant", "content": "a"}]
    assert _inject_reasoning(legacy, key)[-1]["reasoning_content"] == "cached thought"
    # recorded turn: the stored message's own reasoning stands
    recorded = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "a",
                 "reasoning_content": "real"}]
    assert _inject_reasoning(recorded, key)[-1]["reasoning_content"] == "real"


# --- the stored record is tied to the turn that owns it ----------------------

def test_deleting_a_turn_clears_its_record(db_path):
    from agent.history import delete_turn_wire, load_turn_wire, store_turn_wire
    from sync.db import DB

    db = DB(str(db_path))
    _session(db)
    store_turn_wire(db, 1, "u1", "a1", [{"role": "user", "content": "old"}])
    assert load_turn_wire(db, 1, "u1", "a1") == [{"role": "user", "content": "old"}]

    delete_turn_wire(db, 1, "u1", "a1")
    assert load_turn_wire(db, 1, "u1", "a1") is None

    # a resend of the same (turn, answer) overwrites rather than appends
    store_turn_wire(db, 1, "u1", "a1", [{"role": "user", "content": "first"}])
    store_turn_wire(db, 1, "u1", "a1", [{"role": "user", "content": "second"}])
    assert load_turn_wire(db, 1, "u1", "a1") == [{"role": "user", "content": "second"}]
    db.close()


def test_regenerate_siblings_keep_their_own_records(db_path):
    """Regenerate forks at the ANSWER node: both branches share the user node
    id. Switching back to the old branch must replay the old branch's bytes,
    and a failed regenerate must not have deleted them."""
    from agent.history import apply_wire_slices, delete_turn_wire, store_turn_wire
    from sync.db import DB

    db = DB(str(db_path))
    _session(db)
    store_turn_wire(db, 1, "u1", "a1", [
        {"role": "user", "content": "q\n\nTURN CONTEXT"},
        {"role": "assistant", "content": "first answer"},
    ])
    # a regenerate starts: it clears only its OWN (new) answer id
    delete_turn_wire(db, 1, "u1", "a2")
    store_turn_wire(db, 1, "u1", "a2", [
        {"role": "user", "content": "q\n\nTURN CONTEXT"},
        {"role": "assistant", "content": "second answer"},
    ])
    # a failed regenerate leaves a1 alone
    delete_turn_wire(db, 1, "u1", "a3")

    old_branch = [
        {"role": "user", "content": "q", "nodeId": "u1"},
        {"role": "assistant", "content": "first answer", "nodeId": "a1"},
    ]
    new_branch = [
        {"role": "user", "content": "q", "nodeId": "u1"},
        {"role": "assistant", "content": "second answer", "nodeId": "a2"},
    ]
    assert apply_wire_slices(db, 1, old_branch).messages[-1]["content"] == "first answer"
    assert apply_wire_slices(db, 1, new_branch).messages[-1]["content"] == "second answer"
    db.close()


def test_deleting_a_node_deletes_its_record(db_path):
    from agent.history import load_turn_wire, store_turn_wire
    from api import chat_nodes
    from sync.db import DB

    db = DB(str(db_path))
    _session(db)
    store_turn_wire(db, 1, "u1", "a1", [{"role": "user", "content": "old"}])
    chat_nodes.save_nodes(db, 1, None, ["u1"])
    assert load_turn_wire(db, 1, "u1", "a1") is None
    db.close()


def test_budget_dropping_only_cuts_at_turn_boundaries():
    """A stored turn can contain extra user messages (the retry instruction, a
    steer). Dropping at one of those would leave an instruction with no
    question — only the client's turn starts may be cut."""
    from agent.history import enforce_budget

    turn_a = _turn(0, 3_000)
    # turn A grew a retry instruction: user, assistant(call), tool, user(retry),
    # assistant(answer)
    turn_a.append({"role": "user", "content": "Your last reply contained no visible text"})
    turn_a.append({"role": "assistant", "content": "answer 0"})
    turn_b = _turn(1, 3_000)
    msgs = turn_a + turn_b
    starts = [0, len(turn_a)]

    out = enforce_budget(msgs, 6_000, keep_recent=1, turn_starts=starts)
    assert out[0]["role"] == "user"
    assert out[0]["content"] == "q1" or out[0]["content"].startswith("q"), \
        "a turn must start on its own question, never on a synthetic instruction"
    assert not out[0]["content"].startswith("Your last reply")


def test_reasoning_counts_toward_the_budget():
    from agent.history import _size

    assert _size({"role": "assistant", "content": "x",
                  "reasoning_content": "y" * 100}) >= 101
