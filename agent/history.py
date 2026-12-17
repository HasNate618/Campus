"""Conversation history as the model sees it: stored wire replay + budget.

Two jobs, both about prefix caching. An upstream gateway caches the longest
shared PREFIX of the request, so every byte before the new turn must match what
was sent last turn:

1. **Replay is byte-identical.** The client rebuilds history from tree nodes
   (web/src/lib/chatHistory.ts), and that reconstruction cannot be exact — the
   provider's tool-call ids, the exact JSON the server put in each tool message,
   the narration and reasoning_content of a tool-calling assistant message, the
   attachment manifest and per-turn context appended server-side, and the real
   interleaving of a multi-iteration turn are all lost or re-serialized
   differently. So `run_turn` records the exact messages it put on the wire for
   the turn (`store_turn_wire`), and `apply_wire_slices` swaps the client's
   reconstruction of that turn for the stored bytes on the next request. Turns
   recorded before this existed fall back to the reconstruction.

2. **Budgeting is batched and deterministic.** Over budget, the oldest tool
   results are cleared (never the newest few), then the oldest whole turns are
   dropped. Clearing in one batch down to 80% of the budget keeps the frontier
   from moving every turn — an advancing frontier invalidates every token after
   it on each turn it moves.
"""
from __future__ import annotations

import json
from typing import NamedTuple

# Same defaults the client used when it owned this rule.
DEFAULT_BUDGET_CHARS = 600_000
DEFAULT_KEEP_RECENT = 3
# When over budget, clear down to this fraction so the next few turns stay put.
BATCH_TARGET = 0.8
_PLACEHOLDER_ARGS_CHARS = 60


def delete_turn_wire(db, session_id: int | None, turn_node_id: str | None,
                     assistant_node_id: str | None = None) -> None:
    """Drop stored record(s) for a turn.

    Called when a turn STARTS (for its own answer node id): edit-and-resend and
    regenerate reuse the user node id, so a resend that fails must not leave the
    superseded record under that id for a later turn to replay. Regenerate mints
    a NEW answer node id, so clearing the new id leaves the sibling branch's
    record intact — which is what makes switching back to that branch replay the
    right bytes. Without an assistant id, every record for the turn is dropped.
    """
    if session_id is None or not turn_node_id:
        return
    try:
        db.conn.execute("SAVEPOINT wire")
        if assistant_node_id is None:
            db.conn.execute(
                "DELETE FROM chat_turn_wire WHERE session_id=? AND turn_node_id=?",
                (session_id, turn_node_id))
        else:
            db.conn.execute(
                "DELETE FROM chat_turn_wire WHERE session_id=? AND turn_node_id=?"
                " AND assistant_node_id=?",
                (session_id, turn_node_id, assistant_node_id))
        db.conn.execute("RELEASE SAVEPOINT wire")
        db.conn.commit()
    except Exception as e:
        try:
            db.conn.execute("ROLLBACK TO SAVEPOINT wire")
            db.conn.execute("RELEASE SAVEPOINT wire")
        except Exception:
            pass
        print(f"  [history] wire delete failed (turn continues): {e!r}", flush=True)


def store_turn_wire(db, session_id: int | None, turn_node_id: str | None,
                    assistant_node_id: str | None,
                    messages: list[dict]) -> None:
    """Persist the exact wire messages a turn contributed, keyed by the turn's
    user node id and its answer node id. Replaces any earlier record for the
    same pair.

    A failure rolls back to its savepoint: leaving the DELETE plus a partial
    INSERT pending on the shared connection would let the next commit in the
    caller persist a truncated record, and a replay would silently lose the tail
    of the turn.
    """
    if session_id is None or not turn_node_id or not assistant_node_id:
        return
    try:
        db.conn.execute("SAVEPOINT wire")
        db.conn.execute(
            "DELETE FROM chat_turn_wire WHERE session_id=? AND turn_node_id=?"
            " AND assistant_node_id=?",
            (session_id, turn_node_id, assistant_node_id))
        for seq, m in enumerate(messages):
            db.conn.execute(
                "INSERT INTO chat_turn_wire"
                " (session_id, turn_node_id, assistant_node_id, seq, msg_json)"
                " VALUES (?,?,?,?,?)",
                (session_id, turn_node_id, assistant_node_id, seq,
                 json.dumps(m, default=str)))
        db.conn.execute("RELEASE SAVEPOINT wire")
        db.conn.commit()
    except Exception as e:  # a cache record must never fail a turn
        try:
            db.conn.execute("ROLLBACK TO SAVEPOINT wire")
            db.conn.execute("RELEASE SAVEPOINT wire")
        except Exception:
            try:
                db.conn.rollback()
            except Exception:
                pass
        print(f"  [history] wire store failed (turn continues): {e!r}", flush=True)


def load_turn_wire(db, session_id: int, turn_node_id: str,
                   assistant_node_id: str) -> list[dict] | None:
    """The stored wire messages for one turn, or None when it was not recorded."""
    try:
        rows = db.conn.execute(
            "SELECT msg_json FROM chat_turn_wire"
            " WHERE session_id=? AND turn_node_id=? AND assistant_node_id=?"
            " ORDER BY seq",
            (session_id, turn_node_id, assistant_node_id)).fetchall()
    except Exception:
        return None
    if not rows:
        return None
    out: list[dict] = []
    for r in rows:
        try:
            m = json.loads(r[0])
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(m, dict):
            out.append(m)
    return out or None


def _strip_node_id(m):
    if isinstance(m, dict) and "nodeId" in m:
        return {k: v for k, v in m.items() if k != "nodeId"}
    return m


class PreparedHistory(NamedTuple):
    """What the request should send, plus what the budget pass needs to know."""
    messages: list[dict]
    # Index of the first message of each turn. A turn can contain more user
    # messages (the retry instruction, steering, the tool-limit nudge) — only
    # these indices are turn boundaries for budget dropping.
    turn_starts: list[int]
    # Whether the LAST turn came from a stored record (so it already carries its
    # own reasoning passback and must not have another message's patched in).
    last_recorded: bool


def _segment_assistant_id(segment: list) -> str | None:
    """The answer node id the client tagged on this turn's assistant messages."""
    for m in segment:
        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("nodeId"):
            return str(m["nodeId"])
    return None


def apply_wire_slices(db, session_id: int | None,
                      messages: list[dict]) -> PreparedHistory:
    """Replace each client-reconstructed turn with the exact bytes sent.

    The client tags each user message with the node id of that turn and its
    assistant messages with the answer node id (regenerate forks at the answer,
    so two branches share a user node). A turn is everything from that user
    message up to the next user message. When the turn has a stored record its
    messages are used verbatim; otherwise the client's messages stand (with the
    client-only `nodeId` field removed, since a provider may reject unknown
    message keys).
    """
    out: list[dict] = []
    turn_starts: list[int] = []
    last_recorded = False
    if session_id is None:
        return PreparedHistory(
            [_strip_node_id(m) for m in messages], [], False)
    i, n = 0, len(messages)
    while i < n:
        m = messages[i]
        node_id = m.get("nodeId") if isinstance(m, dict) else None
        if isinstance(m, dict) and m.get("role") == "user" and node_id:
            j = i + 1
            while j < n and not (isinstance(messages[j], dict)
                                 and messages[j].get("role") == "user"):
                j += 1
            segment = messages[i:j]
            assistant_id = _segment_assistant_id(segment[1:])
            stored = (load_turn_wire(db, session_id, str(node_id), assistant_id)
                      if assistant_id else None)
            turn_starts.append(len(out))
            if stored:
                out.extend(stored)
                last_recorded = True
            else:
                out.extend(_strip_node_id(x) for x in segment)
                last_recorded = False
            i = j
            continue
        out.append(_strip_node_id(m))
        i += 1
    return PreparedHistory(out, turn_starts, last_recorded)


# What one attached picture is charged against the budget. Providers price an
# image by its dimensions (~1-2k tokens), not by the length of its base64 — and
# counting the base64 would make one rendered page look like half a million
# characters of history and drop every other turn.
IMAGE_PART_CHARS = 6_000


def _size(msg: dict) -> int:
    c = msg.get("content")
    if isinstance(c, str):
        n = len(c)
    elif c is None:
        n = 0
    elif isinstance(c, list):
        n = 0
        for part in c:
            if isinstance(part, dict) and part.get("type") == "image_url":
                n += IMAGE_PART_CHARS
            else:
                n += len(json.dumps(part, default=str))
    else:
        n = len(json.dumps(c, default=str))
    # Replayed assistant messages carry their chain-of-thought too (the
    # provider requires the passback), so it is part of the payload.
    for key in ("reasoning", "reasoning_content"):
        r = msg.get(key)
        if isinstance(r, str):
            n += len(r)
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            if isinstance(fn, dict):
                n += len(str(fn.get("arguments") or ""))
    return n


def enforce_budget(messages: list[dict], budget_chars: int | None = None,
                   keep_recent: int = DEFAULT_KEEP_RECENT,
                   turn_starts: list[int] | None = None) -> list[dict]:
    """Bound the payload: clear oldest tool results, then drop oldest turns.

    Deterministic for a given input list and budget — that is what lets the
    cleared prefix stay byte-identical across turns instead of shifting each
    time. Clearing is batched (down to BATCH_TARGET of the budget) so the
    frontier moves every few turns rather than every turn.
    """
    budget = int(budget_chars or DEFAULT_BUDGET_CHARS)
    if budget <= 0:
        budget = DEFAULT_BUDGET_CHARS
    msgs = [dict(m) if isinstance(m, dict) else m for m in messages]
    # Turn boundaries: the caller's list when it has one (a stored turn can
    # contain extra user messages — the retry instruction, a steer, the
    # tool-limit nudge — and cutting there would orphan them), else every user
    # message.
    if turn_starts is None:
        bounds = [i for i, m in enumerate(msgs)
                  if isinstance(m, dict) and m.get("role") == "user"]
    else:
        bounds = [i for i in turn_starts if 0 <= i < len(msgs)]
    calls: dict[str, tuple[str, str]] = {}
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for tc in m.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            if isinstance(fn, dict):
                calls[str(tc.get("id"))] = (
                    str(fn.get("name") or "tool"), str(fn.get("arguments") or "{}"))

    def total() -> int:
        return sum(_size(m) for m in msgs if isinstance(m, dict))

    target = int(budget * BATCH_TARGET)
    masked: set[int] = set()
    while total() > budget:
        changed = False
        tool_idx = [i for i, m in enumerate(msgs)
                    if isinstance(m, dict) and m.get("role") == "tool"
                    and i not in masked]
        floor = min(keep_recent, len(tool_idx))
        while len(tool_idx) > floor and total() > target:
            i = tool_idx.pop(0)
            masked.add(i)
            m = msgs[i]
            original = m.get("content")
            if not isinstance(original, str):
                original = json.dumps(original, default=str)
            name, args = calls.get(str(m.get("tool_call_id")), ("tool", "{}"))
            short = (args if len(args) <= _PLACEHOLDER_ARGS_CHARS
                     else args[:_PLACEHOLDER_ARGS_CHARS] + "…")
            ph = f"[tool result cleared: {name}({short}) {len(original)} chars]"
            if len(ph) >= len(original):
                continue  # masking would grow the payload
            m["content"] = ph
            changed = True
        if total() <= budget:
            break
        # Still over: drop the oldest whole turns (a turn start and everything
        # up to the next one), in a batch, down to the target.
        while total() > target and len(bounds) > 1:
            cut = bounds[1]
            del msgs[:cut]
            masked = {i - cut for i in masked if i >= cut}
            bounds = [b - cut for b in bounds[1:]]
            changed = True
        if total() <= budget or not changed:
            break
    return msgs
