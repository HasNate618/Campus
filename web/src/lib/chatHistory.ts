/**
 * The conversation, as the model sees it.
 *
 * Campus used to send only user/assistant prose: every tool call and its result
 * was dropped before the request. On one live session that was 96% of the
 * evidence, so the model had no record of what it had actually read or written —
 * only of what it had SAID, and it would build on its own unbacked claims.
 *
 * This module rebuilds the STRUCTURE of the transcript from the node tree: which
 * turns are on the branch, which calls belong to which assistant message, and a
 * per-result cap so one huge read cannot blow the upload. Each user message is
 * tagged with `nodeId`.
 *
 * It is not the authority on the BYTES. The server records the exact messages
 * each turn put on the wire and swaps its record in for this reconstruction
 * (agent/history.py) — provider tool-call ids, JSON formatting, narration,
 * reasoning_content and server-appended context cannot be rebuilt here, and a
 * prompt-prefix cache breaks at the first divergent token. Budget enforcement
 * lives there too, batched so the cleared prefix stays put.
 */

export interface HistoryNode {
	id: string;
	parentId: string | null;
	role: string;
	content: string;
	intermediate?: boolean;
	tool?: string;
	args?: unknown;
	result?: unknown;
}

export interface WireMessage {
	role: "system" | "user" | "assistant" | "tool";
	content: string;
	tool_calls?: {
		id: string;
		type: "function";
		function: { name: string; arguments: string };
	}[];
	tool_call_id?: string;
	/** The tree node this message was rebuilt from. The server swaps in the exact
	 *  bytes the turn sent; stripped before the message reaches the model. */
	nodeId?: string;
}

export interface HistoryOptions {
	/** Hard cap per tool result, so one huge read cannot bust the upload. */
	perResultCapChars?: number;
}

/**
 * Budget when the model's window is unknown. Tool output is JSON-ish, so a token
 * is nearer 2.5-3 chars than 4; 600k chars lands around 200-250k tokens, which
 * the models in this gateway handle, while still bounding a runaway session.
 * Enforced server-side (agent/history.py), which is why it is only computed here.
 */
export const DEFAULT_BUDGET_CHARS = 600_000;
/** Matches agent/chat.py truncate_result's backstop: history shows what the turn showed. */
export const PER_RESULT_CAP_CHARS = 36_000;

const callId = (nodeId: string) => `call_${nodeId}`;

function argsText(node: HistoryNode): string {
	const a = node.args;
	if (typeof a === "string") return a;
	try {
		return JSON.stringify(a ?? {});
	} catch {
		return "{}";
	}
}

/**
 * The result text for one tool node.
 *
 * `null`/`undefined` means the call never came back (the turn was interrupted),
 * which is information the model must not lose: an empty string would read as
 * "the tool ran and returned nothing".
 */
function resultText(node: HistoryNode): string {
	const r = node.result;
	if (r === undefined || r === null) return "[no result: the call was interrupted]";
	if (typeof r === "string") return r;
	try {
		return JSON.stringify(r);
	} catch {
		return String(r);
	}
}

/**
 * The path, plus the tool nodes hanging off it.
 *
 * `pathFor` walks parents only, and a turn's tool nodes are CHILDREN of the
 * assistant node that ended that turn — siblings of the next user message. So the
 * ancestor path never contains them, and feeding `pathFor()` straight to
 * `buildHistory` silently sends prose only. A tool node that IS on the path is
 * skipped here so it cannot be emitted twice under the same call id.
 */
export function historyNodes(pathNodes: HistoryNode[], allNodes: HistoryNode[]): HistoryNode[] {
	const onPath = new Set(pathNodes.map((n) => n.id));
	const toolsByParent = new Map<string, HistoryNode[]>();
	for (const n of allNodes) {
		if (n.role !== "tool" || !n.parentId) continue;
		if (onPath.has(n.id) || !onPath.has(n.parentId)) continue;
		const list = toolsByParent.get(n.parentId) ?? [];
		list.push(n);
		toolsByParent.set(n.parentId, list);
	}
	if (!toolsByParent.size) return pathNodes;
	const out: HistoryNode[] = [];
	for (const n of pathNodes) {
		out.push(n);
		const kids = toolsByParent.get(n.id);
		if (kids?.length) out.push(...kids);
	}
	return out;
}

interface Entry {
	msg: WireMessage;
	kind: "user" | "assistant" | "tool" | "call";
	node?: HistoryNode;
}

/**
 * Chronological wire messages for `nodes` (the flattened path + its tool children).
 *
 * Campus hangs a turn's tool nodes off the assistant node that ENDED that turn,
 * which is the reverse of how they were produced. The reconstruction is the real
 * chronology, which is also the shape the endpoint requires: the assistant message
 * that requested the tools, then one `tool` message per result, then the assistant
 * message carrying the answer.
 */
export function buildHistory(nodes: HistoryNode[], opts: HistoryOptions = {}): WireMessage[] {
	const perResultCap = Math.max(1_000, opts.perResultCapChars ?? PER_RESULT_CAP_CHARS);

	// `nodes` is the path PLUS its tool children, and a tool node's parent is the
	// assistant that ended that turn. Group them once; the main loop emits them
	// with that parent and skips the standalone tool entries, so a tool that is
	// also on the path is still emitted exactly once.
	const toolsByParent = new Map<string, HistoryNode[]>();
	const seenTool = new Set<string>();
	for (const n of nodes) {
		if (n.role !== "tool" || !n.parentId || seenTool.has(n.id)) continue;
		seenTool.add(n.id);
		const list = toolsByParent.get(n.parentId) ?? [];
		list.push(n);
		toolsByParent.set(n.parentId, list);
	}

	const entries: Entry[] = [];
	for (const n of nodes) {
		if (n.role === "tool") continue; // emitted with its parent
		if (n.role === "user") {
			entries.push({
				msg: { role: "user", content: n.content || "", nodeId: n.id },
				kind: "user",
				node: n,
			});
			continue;
		}
		if (n.role !== "assistant") continue;
		const calls = toolsByParent.get(n.id) ?? [];
		if (!calls.length) {
			entries.push({
				msg: { role: "assistant", content: n.content || "", nodeId: n.id },
				kind: "assistant",
				node: n,
			});
			continue;
		}
		entries.push({
			msg: {
				role: "assistant",
				content: "",
				// The answer node id: regenerate forks here, so two branches can
				// share a user node — the server keys its stored bytes by this.
				nodeId: n.id,
				tool_calls: calls.map((t) => ({
					id: callId(t.id),
					type: "function" as const,
					function: { name: t.tool || "tool", arguments: argsText(t) },
				})),
			},
			kind: "call",
			node: n,
		});
		for (const t of calls) {
			let text = resultText(t);
			if (text.length > perResultCap) {
				text = `${text.slice(0, perResultCap)}\n…[truncated for history: the result was ${text.length} chars]`;
			}
			entries.push({
				msg: { role: "tool", tool_call_id: callId(t.id), content: text },
				kind: "tool",
				node: t,
			});
		}
		// whatever the model actually said, after the tools
		if ((n.content || "").trim()) {
			entries.push({
				msg: { role: "assistant", content: n.content, nodeId: n.id },
				kind: "assistant",
				node: n,
			});
		}
	}

	return entries.map((e) => e.msg);
}

/**
 * How many characters this model can take.
 *
 * ~2 chars of tool output per token (JSON paths and punctuation tokenize denser
 * than prose), with half the window reserved for schemas, system prompt, the
 * answer and the model's own reasoning. Unknown windows get the default, which
 * is sized for the hosted models in this gateway.
 */
export function budgetForModel(
	contextTokens: number | null | undefined,
	reserveChars = 60_000,
): number {
	if (!contextTokens || contextTokens <= 0) return DEFAULT_BUDGET_CHARS;
	const usable = contextTokens * 2 - reserveChars;
	return Math.max(20_000, Math.round(usable));
}
