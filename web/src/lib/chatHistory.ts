/**
 * The conversation, as the model sees it.
 *
 * Campus used to send only user/assistant prose: every tool call and its result
 * was dropped before the request. On one live session that was 96% of the
 * evidence, so the model had no record of what it had actually read or written —
 * only of what it had SAID, and it would build on its own unbacked claims.
 *
 * Production harnesses send the tool trace and bound it: Codex CLI includes prior
 * turns' calls and outputs and compacts near the window; the Claude API's
 * `clear_tool_uses` clears the OLDEST results first; Claude Code keeps the last N
 * and replaces the rest; OpenHands masks observations or summarises the middle.
 *
 * This is that rule, applied to the WHOLE payload:
 *   1. each result is capped at what the in-turn loop would have shown anyway
 *      (agent/chat.py truncate_result), so history matches what the model saw;
 *   2. while the payload is over budget, mask the oldest results with a short
 *      placeholder — never the newest few;
 *   3. if masking is not enough (huge prose, or a floor of placeholders that is
 *      itself over budget), drop the oldest whole turns.
 * Ordering is preserved throughout, and nothing is dropped without a marker.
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
}

export interface HistoryOptions {
	/** Characters of the WHOLE payload (prose, arguments, results) allowed. */
	budgetChars?: number;
	/** Newest tool results that are never masked while a cheaper option exists. */
	keepRecentToolResults?: number;
	/** Hard cap per tool result, so one huge read cannot bust the payload. */
	perResultCapChars?: number;
}

/**
 * Budget when the model's window is unknown. Tool output is JSON-ish, so a token
 * is nearer 2.5-3 chars than 4; 600k chars lands around 200-250k tokens, which
 * the models in this gateway handle, while still bounding a runaway session.
 */
export const DEFAULT_BUDGET_CHARS = 600_000;
/** Newest results that survive masking. Also what the last-resort pass gives up. */
export const DEFAULT_KEEP_RECENT = 3;
/** Matches agent/chat.py truncate_result's backstop: history shows what the turn showed. */
export const PER_RESULT_CAP_CHARS = 36_000;
/** Arguments are identified, not reproduced, inside a placeholder. */
const PLACEHOLDER_ARGS_CHARS = 60;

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

function shortArgs(node: HistoryNode): string {
	const s = argsText(node);
	return s.length <= PLACEHOLDER_ARGS_CHARS ? s : `${s.slice(0, PLACEHOLDER_ARGS_CHARS)}…`;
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
	masked?: boolean;
}

const sizeOf = (e: Entry): number =>
	(e.msg.content?.length ?? 0) +
	(e.msg.tool_calls?.reduce((n, c) => n + c.function.arguments.length, 0) ?? 0);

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
	const budget = opts.budgetChars ?? DEFAULT_BUDGET_CHARS;
	const keepRecent = opts.keepRecentToolResults ?? DEFAULT_KEEP_RECENT;
	const perResultCap = Math.max(
		1_000,
		Math.min(opts.perResultCapChars ?? PER_RESULT_CAP_CHARS, budget),
	);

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
			entries.push({ msg: { role: "user", content: n.content || "" }, kind: "user", node: n });
			continue;
		}
		if (n.role !== "assistant") continue;
		const calls = toolsByParent.get(n.id) ?? [];
		if (!calls.length) {
			entries.push({ msg: { role: "assistant", content: n.content || "" }, kind: "assistant", node: n });
			continue;
		}
		entries.push({
			msg: {
				role: "assistant",
				content: "",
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
			entries.push({ msg: { role: "assistant", content: n.content }, kind: "assistant", node: n });
		}
	}

	const total = () => entries.reduce((n, e) => n + sizeOf(e), 0);

	// Pass 1: mask the oldest results with a SHORT placeholder. The placeholder
	// names the tool and its size but never repeats the arguments — an earlier
	// version embedded them, and masking a small result with 67k-char arguments
	// made the payload BIGGER.
	const maskOldest = (): boolean => {
		const toolIdx = entries
			.map((e, i) => (e.kind === "tool" && !e.masked ? i : -1))
			.filter((i) => i >= 0);
		const floor = Math.min(keepRecent, toolIdx.length);
		if (toolIdx.length <= floor) return false;
		const i = toolIdx[0];
		const original = entries[i].msg.content.length;
		const placeholder =
			`[tool result cleared: ${entries[i].node?.tool || "tool"}` +
			`(${shortArgs(entries[i].node as HistoryNode)}) ${original} chars]`;
		// A placeholder is not free: masking a 40-char result with a 90-char note
		// makes the payload BIGGER. Treat "nothing left worth masking" as the end
		// of this pass so the caller drops turns instead.
		if (entries[i].masked || placeholder.length >= original) {
			entries[i].masked = true;      // never reconsider this slot
			return true;
		}
		entries[i].msg.content = placeholder;
		entries[i].masked = true;
		return true;
	};

	// Pass 2: masking is not always enough — the placeholders themselves have a
	// floor, and prose is never maskable. Drop the oldest whole turns instead,
	// then give up the newest results too rather than overflow the window.
	const dropOldestTurn = (): boolean => {
		const userIdx = entries.map((e, i) => (e.kind === "user" ? i : -1)).filter((i) => i >= 0);
		if (userIdx.length <= 1) return false;
		const cut = userIdx[1]; // keep everything from the second user message on
		entries.splice(0, cut);
		return true;
	};

	const maskable = () =>
		entries.some(
			(e) =>
				e.kind === "tool" && !e.masked && e.msg.content.length > 120,
		);

	while (total() > budget) {
		if (maskable() && maskOldest()) continue;
		if (dropOldestTurn()) continue;
		break; // one turn left and still over: this model cannot hold the session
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
