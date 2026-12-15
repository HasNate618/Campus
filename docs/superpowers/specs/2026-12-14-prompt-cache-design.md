# Prompt-Prefix Cache Design

**Goal:** a multi-turn conversation should re-send as few uncached tokens as
possible on each turn. The upstream gateways (OpenAI / DeepSeek / Anthropic via
Bifrost) cache on the longest shared token PREFIX of the request, so the whole
game is: the bytes before the new turn must be identical to the bytes sent last
turn.

## What breaks the prefix today

1. **Volatile content in the system message.** `run_turn` builds
   `system = build_system_prompt() + prior_context + view_block`, and that text
   contains `CURRENT TIME` (per-minute), the grade line ("as of now"), the view
   block and `prior_context` (the previous turn's tool digest, rewritten every
   turn). All of it precedes the history, so a change invalidates the transcript
   behind it — which is the entire conversation. `context.py` already sorts the
   prompt "dynamic last", but last inside the system prompt is still first in
   the request.
2. **History replay is not byte-identical.** The client rebuilds history from
   tree nodes (`web/src/lib/chatHistory.ts`):
   - tool results: server wrote `json.dumps(result)` (`", "`, `": "`, ASCII
     escapes), client replays `JSON.stringify(result)` (`","`, `":"`);
   - `tool_call` ids: provider ids in-turn vs `call_<nodeId>` on replay;
   - the tool-calling assistant message carried narration content and
     `reasoning_content` in-turn; replay sends `content: ""` and no reasoning;
   - the attachment manifest and any injected context were appended server-side
     to the user message; replay sends only the typed text;
   - a multi-iteration turn (call → result → call → result → answer) is
     flattened into one assistant message carrying every call.
3. **`_inject_reasoning` patches only the last assistant message**, so a
   message that carried `reasoning_content` on turn N loses it on turn N+1.
4. **The tool digest (`prior_context`) duplicates the tool trace** that history
   now carries, and changes every turn.
5. **Budget masking (`chatHistory.ts`) masks one oldest result at a time** as
   the payload grows, so near the budget the frontier advances every turn and
   everything after it misses.

## Design

**System message = slow-changing only.** `build_system_prompt` keeps identity,
rules, environment, terms, course scope (counts + grade), memory card and the
7-day upcoming list. All of it is still rebuilt from live DB state every turn —
it just only changes bytes when the underlying data changes (a sync, a day
rollover).

**Per-turn block travels with the user message.** `build_turn_context` renders
`CURRENT TIME` + the current-view block. `run_turn` appends it to the *current*
user message (after the typed text, the manifest, and any images), which is the
last thing in the request. Nothing volatile precedes the transcript.

**Server-authoritative wire replay.** `run_turn` records the exact messages it
put on the wire for the turn — the user message as augmented (manifest + turn
block), every tool-calling assistant message with its reasoning, every tool
result string, the final assistant message — into `chat_turn_wire` keyed by
`(session_id, turn_node_id, assistant_node_id)`: the user node id that starts
the turn and the answer node id that ends it (regenerate forks at the answer,
so two branches share a user node and must not share a record). The client tags
each user message with `nodeId` and each assistant message with its node id; on
the next request the server swaps that turn's client reconstruction for the
stored slice. Turns with no stored slice (old conversations, a failed resend)
fall back to today's reconstruction, with `nodeId` stripped. This one mechanism fixes (2) and (3)
and keeps the real multi-iteration interleaving.

**Budget enforcement moves server-side** (`agent/history.py`), applied to the
assembled history before the request. It is the same rule as `chatHistory.ts`
(mask oldest tool results, then drop oldest whole turns) but **batched**: once
over budget it clears until 80% of the budget, so the mask frontier moves once
every several turns instead of every turn. The client sends the character budget
it derived from the model's context window (`budget_chars`); its `buildHistory`
keeps only the structural rebuild and the per-result cap.

**The digest is no longer injected.** `store_turn_digest` keeps writing
`chat_messages` rows for the sync/digest scanner; `load_turn_digest` is unused
by the chat path.

## Trade-offs accepted

- **Image attachments stay in the replayed history.** A turn's base64 image parts
  are part of its stored wire record, so every later turn re-sends those bytes
  (previously the client reconstruction dropped images after their turn). They
  are part of the cached prefix and are what makes the replay byte-identical; a
  placeholder would break the prefix at that turn every turn. They count toward
  the budget, so a very large image is eventually dropped with its turn.
- **The stored record is cleared when a turn starts.** Edit-and-resend and
  regenerate reuse the user node id, so `_do_turn` deletes the old record first;
  a failed resend then falls back to reconstruction instead of replaying the
  superseded turn under that id.

## Non-goals

- Provider-specific cache controls (`cache_control` breakpoints, OpenAI
  `prompt_cache_key`) — the gateway speaks OpenAI-compatible chat completions
  and already gets `x-session-id` affinity.
- Changing what the model is told; this is a re-ordering and byte-fidelity
  change only.
