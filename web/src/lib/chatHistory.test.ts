/**
 * Run: npm test   (node --test inside web/)
 *
 * The bug these lock down: the model used to receive only user/assistant prose,
 * so it had no record of the tool calls and results from earlier turns — and
 * would build on its own unbacked claims ("file rewritten") with nothing to
 * check them against.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
	budgetForModel,
	buildHistory,
	DEFAULT_BUDGET_CHARS,
	historyNodes,
	type HistoryNode,
} from "./chatHistory.ts";

const node = (n: Partial<HistoryNode> & { id: string; role: string }): HistoryNode => ({
	parentId: null,
	content: "",
	...n,
});

/** user -> assistant(final, with a tool child) */
function oneToolTurn(result = "FILE BODY: alpha beta"): HistoryNode[] {
	return [
		node({ id: "u1", role: "user", content: "read notes.md" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "It says alpha beta." }),
		node({
			id: "t1",
			role: "tool",
			parentId: "a1",
			tool: "content_read_file",
			args: { path: "notes.md" },
			result,
		}),
	];
}

test("tool calls and results reach the model, in the order they were produced", () => {
	const wire = buildHistory(oneToolTurn());

	assert.deepEqual(
		wire.map((m) => m.role),
		["user", "assistant", "tool", "assistant"],
		"request-then-result-then-answer, not answer-then-result",
	);

	const call = wire[1];
	assert.ok(call.tool_calls?.length === 1);
	assert.equal(call.tool_calls[0].function.name, "content_read_file");
	assert.equal(call.tool_calls[0].function.arguments, JSON.stringify({ path: "notes.md" }));

	// the pairing means the endpoint accepts it
	assert.equal(wire[2].tool_call_id, call.tool_calls[0].id);
	assert.equal(wire[2].content, "FILE BODY: alpha beta");
	assert.equal(wire[3].content, "It says alpha beta.");
});

test("results are sent in full while under budget", () => {
	const big = "x".repeat(40_000);
	const wire = buildHistory(oneToolTurn(big), { budgetChars: 150_000 });
	const tool = wire.find((m) => m.role === "tool");
	assert.equal(tool?.content.length, 40_000);
	assert.ok(!tool?.content.startsWith("[tool result cleared"));
});

test("the oldest results are masked first, and the newest are kept whole", () => {
	// five turns, 40k chars each = 200k, over a 100k budget
	const nodes: HistoryNode[] = [];
	for (let i = 0; i < 5; i++) {
		nodes.push(node({ id: `u${i}`, role: "user", content: `q${i}` }));
		nodes.push(node({ id: `a${i}`, role: "assistant", parentId: `u${i}`, content: `a${i}` }));
		nodes.push(
			node({
				id: `t${i}`,
				role: "tool",
				parentId: `a${i}`,
				tool: "content_read_file",
				args: { path: `f${i}.md` },
				result: `${i}`.repeat(40_000),
			}),
		);
	}
	const wire = buildHistory(nodes, { budgetChars: 100_000, keepRecentToolResults: 2 });
	const tools = wire.filter((m) => m.role === "tool");
	const masked = tools.filter((m) => m.content.startsWith("[tool result cleared"));

	assert.equal(tools.length, 5);
	assert.ok(masked.length >= 3, "old results must be the ones dropped");
	assert.ok(!tools[4].content.startsWith("[tool result cleared"), "newest stays whole");
	assert.ok(!tools[3].content.startsWith("[tool result cleared"), "second newest stays whole");

	// a masked result still says what ran, with what, and how big it was
	assert.match(masked[0].content, /content_read_file/);
	assert.match(masked[0].content, /f0\.md/);
	assert.match(masked[0].content, /40000 chars/);

	// and the total is back under budget
	const total = tools.reduce((n, m) => n + m.content.length, 0);
	assert.ok(total <= 100_000, `expected <= 100000, got ${total}`);
});

test("narration-only assistant nodes are kept as plain assistant text", () => {
	const wire = buildHistory([
		node({ id: "u1", role: "user", content: "check my grades" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "Let me look.", intermediate: true }),
	]);
	assert.deepEqual(
		wire.map((m) => [m.role, m.content]),
		[
			["user", "check my grades"],
			["assistant", "Let me look."],
		],
	);
});

test("a tool node whose parent is not on the path is not sent unpaired", () => {
	// An unpaired tool message is a 400 from the gateway, so it must be dropped
	// rather than sent alone.
	const wire = buildHistory([node({ id: "t9", role: "tool", parentId: "gone", tool: "x", result: "y" })]);
	assert.equal(wire.filter((m) => m.role === "tool").length, 0);
});

test("multi-round turns nest correctly", () => {
	// user -> tool -> narration -> tool -> answer
	const wire = buildHistory([
		node({ id: "u1", role: "user", content: "do it" }),
		node({
			id: "a1",
			role: "assistant",
			parentId: "u1",
			content: "First, the file.",
			intermediate: true,
		}),
		node({ id: "t1", role: "tool", parentId: "a1", tool: "content_read_file", args: { path: "a" }, result: "AAA" }),
		node({ id: "a2", role: "assistant", parentId: "t1", content: "Now edit it.", intermediate: true }),
		node({ id: "t2", role: "tool", parentId: "a2", tool: "file_edit", args: { path: "a" }, result: "edited: true" }),
		node({ id: "a3", role: "assistant", parentId: "t2", content: "Done." }),
	]);
	assert.deepEqual(
		wire.map((m) => m.role),
		["user", "assistant", "tool", "assistant", "assistant", "tool", "assistant", "assistant"],
	);
});

test("tool nodes are picked up even though they are off the ancestor path", () => {
	// The real shape: tools are children of the assistant node, siblings of the
	// NEXT user message — so pathFor() alone never returns them.
	const all: HistoryNode[] = [
		node({ id: "u1", role: "user", content: "read it" }),
		node({ id: "a1", role: "assistant", parentId: "u1", content: "It says alpha." }),
		node({ id: "t1", role: "tool", parentId: "a1", tool: "content_read_file", args: { path: "x" }, result: "alpha" }),
		node({ id: "u2", role: "user", parentId: "a1", content: "thanks" }),
		node({ id: "a2", role: "assistant", parentId: "u2", content: "np" }),
	];
	const path = [all[0], all[1], all[3], all[4]]; // pathFor(): no tool node
	assert.equal(path.filter((n) => n.role === "tool").length, 0);

	const wire = buildHistory(historyNodes(path, all));
	assert.deepEqual(wire.map((m) => m.role), ["user", "assistant", "tool", "assistant", "user", "assistant"]);
	assert.equal(wire[2].content, "alpha");
	assert.equal(wire[2].tool_call_id, wire[1].tool_calls?.[0].id);
});

test("the keep-recent floor cannot hold the budget hostage", () => {
	// Real case: 16 newest results were 1.17M chars between them, so an
	// exemption that ignored their size never masked anything and the payload
	// stayed at ~300k tokens however small the budget was.
	const nodes: HistoryNode[] = [];
	for (let i = 0; i < 20; i++) {
		nodes.push(node({ id: `u${i}`, role: "user", content: `q${i}` }));
		nodes.push(node({ id: `a${i}`, role: "assistant", parentId: `u${i}`, content: "" }));
		nodes.push(
			node({
				id: `t${i}`,
				role: "tool",
				parentId: `a${i}`,
				tool: "content_read_file",
				args: { path: `big${i}.md` },
				result: "z".repeat(100_000),
			}),
		);
	}
	const wire = buildHistory(nodes, { budgetChars: 250_000, keepRecentToolResults: 16 });
	const tools = wire.filter((m) => m.role === "tool");
	const total = tools.reduce((n, m) => n + m.content.length, 0);
	assert.ok(total <= 250_000, `budget must hold: got ${total}`);
	// the newest result survives whole
	assert.equal(tools.at(-1)?.content.length, 100_000);
	// and older ones are masked with an explanation
	assert.match(tools[0].content, /^\[tool result cleared/);
});

test("budgetForModel scales with the model's window", () => {
	assert.equal(budgetForModel(undefined), DEFAULT_BUDGET_CHARS);
	// a 1M-token model can take the whole trace (~2 chars per token, half the
	// window reserved for schemas, system prompt and the answer)
	const big = budgetForModel(1_000_000);
	assert.ok(big > 1_500_000, `expected >1.5M chars for a 1M-token model, got ${big}`);
	// a 32k model stays conservative
	const small = budgetForModel(32_000);
	assert.ok(small <= DEFAULT_BUDGET_CHARS, `expected <= default, got ${small}`);
});
