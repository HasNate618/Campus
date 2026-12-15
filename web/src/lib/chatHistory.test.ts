/**
 * Run: npm test   (node --test inside web/)
 *
 * These lock down the failure that made the model invent work: it received only
 * user/assistant prose, so tool calls and results from earlier turns vanished and
 * it built on its own unbacked claims ("file rewritten").
 *
 * Each test below is written to FAIL if the behaviour is removed — the previous
 * versions passed with the submission penalty at 1.0 and with masking disabled,
 * which is worse than no test at all.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
	budgetForModel,
	buildHistory,
	DEFAULT_BUDGET_CHARS,
	historyNodes,
	PER_RESULT_CAP_CHARS,
	type HistoryNode,
} from "./chatHistory.ts";

const node = (n: Partial<HistoryNode> & { id: string; role: string }): HistoryNode => ({
	parentId: null,
	content: "",
	...n,
});

/** A turn: user -> assistant(answer) with N tool children. */
function turn(i: number, resultChars: number, toolCount = 1): HistoryNode[] {
	const out: HistoryNode[] = [
		node({ id: `u${i}`, role: "user", content: `question ${i}` }),
		node({ id: `a${i}`, role: "assistant", parentId: `u${i}`, content: `answer ${i}` }),
	];
	for (let k = 0; k < toolCount; k++) {
		out.push(
			node({
				id: `t${i}_${k}`,
				role: "tool",
				parentId: `a${i}`,
				tool: "content_read_file",
				args: { path: `f${i}.md` },
				result: "x".repeat(resultChars),
			}),
		);
	}
	return out;
}

test("tool calls and results reach the model, request first then result then answer", () => {
	const wire = buildHistory(turn(0, 20));
	assert.deepEqual(wire.map((m) => m.role), ["user", "assistant", "tool", "assistant"]);
	const call = wire[1].tool_calls?.[0];
	assert.ok(call, "the assistant message must carry the call");
	assert.equal(call.function.name, "content_read_file");
	assert.equal(call.function.arguments, JSON.stringify({ path: "f0.md" }));
	assert.equal(wire[2].tool_call_id, call.id, "the result must answer that call");
	assert.equal(wire[2].content, "x".repeat(20));
	assert.equal(wire[3].content, "answer 0");
});

test("each user message carries its node id so the server can replay the turn", () => {
	// The server swaps its stored wire record in by turn node id; without the tag
	// the reconstruction would be sent as-is, and its bytes differ from what the
	// turn actually sent (tool-call ids, JSON formatting, injected context), which
	// breaks the prompt prefix cache at the first tool call.
	const wire = buildHistory(turn(0, 20));
	assert.equal(wire[0].nodeId, "u0");
	assert.equal(wire.filter((m) => m.role === "tool").every((m) => m.nodeId === undefined), true);
});

test("several calls in one assistant message stay paired, with distinct ids", () => {
	const wire = buildHistory(turn(0, 10, 3));
	const calls = wire[1].tool_calls ?? [];
	const results = wire.filter((m) => m.role === "tool");
	assert.equal(calls.length, 3);
	assert.equal(results.length, 3);
	assert.equal(new Set(calls.map((c) => c.id)).size, 3, "ids must be unique");
	assert.deepEqual(results.map((r) => r.tool_call_id), calls.map((c) => c.id));
});

test("a tool node that is already on the path is not emitted twice", () => {
	// Latent shape: if a tool node is itself an ancestor, historyNodes used to add
	// it a second time -> duplicate call ids, which strict endpoints reject.
	const all = turn(0, 10);
	const pathWithTool = [all[0], all[1], all[2], node({ id: "a2", role: "assistant", parentId: all[2].id, content: "next" })];
	const wire = buildHistory(historyNodes(pathWithTool, all));
	const ids = (wire.filter((m) => m.role === "tool").length);
	assert.equal(ids, 1, "one tool result, not two");
	const callIds = wire.flatMap((m) => (m.tool_calls ?? []).map((c) => c.id));
	assert.equal(new Set(callIds).size, callIds.length, "no duplicate call ids");
});

test("an interrupted call is labelled, not sent as an empty result", () => {
	const interrupted = [
		node({ id: "u1", role: "user", content: "run it" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "done" }),
		// an interrupted call: no result recorded at all
		node({ id: "t1", role: "tool", parentId: "a1", tool: "terminal_run", args: {} }),
	];
	const wire = buildHistory(interrupted);
	const tool = wire.find((m) => m.role === "tool");
	assert.match(tool?.content ?? "", /interrupted/, "an empty string would read as 'returned nothing'");
});

test("a single result is capped at what the turn itself showed", () => {
	const huge = 500_000;
	const wire = buildHistory([
		node({ id: "u1", role: "user", content: "read the whole thing" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "ok" }),
		node({ id: "t1", role: "tool", parentId: "a1", tool: "content_read_file", args: { path: "big" }, result: "y".repeat(huge) }),
	]);
	const tool = wire.find((m) => m.role === "tool");
	assert.ok(tool!.content.length < PER_RESULT_CAP_CHARS + 200, `expected a cap, got ${tool!.content.length}`);
	assert.match(tool!.content, /truncated for history: the result was 500000 chars/);
});

test("narration-only assistant nodes stay as plain text", () => {
	const wire = buildHistory([
		node({ id: "u1", role: "user", content: "check" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "Let me look.", intermediate: true }),
	]);
	assert.deepEqual(wire.map((m) => [m.role, m.content]), [["user", "check"], ["assistant", "Let me look."]]);
});

test("an unpaired tool node is dropped rather than sent alone", () => {
	const wire = buildHistory([node({ id: "t9", role: "tool", parentId: "gone", tool: "x", result: "y" })]);
	assert.equal(wire.filter((m) => m.role === "tool").length, 0);
});

test("budgetForModel scales with the window and has a real floor", () => {
	assert.equal(budgetForModel(undefined), DEFAULT_BUDGET_CHARS);
	assert.equal(budgetForModel(0), DEFAULT_BUDGET_CHARS);
	// 1M-token window: ~2M chars, most of the trace
	assert.ok(budgetForModel(1_000_000) > 1_500_000);
	// 32k window must be MUCH smaller than the default, not merely <= it
	assert.ok(budgetForModel(32_000) < DEFAULT_BUDGET_CHARS / 10, `got ${budgetForModel(32_000)}`);
	assert.equal(budgetForModel(10_000), 20_000, "the floor holds at tiny windows");
});
