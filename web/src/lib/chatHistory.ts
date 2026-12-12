/**
 * The conversation, as the model sees it.
 *
 * Campus used to send only user/assistant prose: every tool call and every tool
 * result was dropped before the request. On a live session that was 96% of the
 * evidence — 400k chars of tool output against 18k of text — so the model had no
 * record of what it had actually read or written, only of what it had SAID. It
 * would then build on its own earlier claim ("file rewritten") that no tool call
 * ever backed.
 *
 * Every production harness sends the tool trace and bounds it instead:
 *   - Codex CLI: prior turns include their tool calls and outputs, compacted
 *     near the window limit.
 *   - Claude API `clear_tool_uses_20250919`: full history client-side, oldest
 *     tool results cleared first with a placeholder, recent ones kept.
 *   - Claude Code "microcompact": keep the last N tool results verbatim,
 *     replace the older ones.
 *   - OpenHands: observation masking, or a rolling summariser (keep head,
 *     summarise the middle, keep the tail).
 *
 * Same rule here: send the real calls and results, keep the newest verbatim,
 * mask the oldest with a placeholder once the payload passes a budget. Nothing
 * disappears silently — a masked result still names the tool, its arguments and
 * how much it returned.
 */

export interface HistoryNode {
	id: string;
	parentId: string | null;
	role: string;
	content: string;
	intermediate?: boolean;
	/** Tool nodes only. */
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
	/** Characters of tool output allowed before the oldest get masked. */
	budgetChars?: number;
	/** Newest tool results that are never masked. */
	keepRecentToolResults?: number;
}

/**
 * Budget when the model's window is unknown. Tool results are JSON-ish, so a
 * token is closer to 2.5-3 chars than 4; 600k chars lands around 200-250k
 * tokens, which the free/hosted models in this gateway handle (one live turn
 * carried ~1.2M chars without complaint) while still bounding a runaway session.
 */
export const DEFAULT_BUDGET_CHARS = 600_000;
export const DEFAULT_KEEP_RECENT = 16;

const callId = (nodeId: string) => `call_${nodeId}`;

function resultText(node: HistoryNode): string {
	const r = node.result;
	if (typeof r === "string") return r;
	if (r === undefined || r === null) return "";
	try {
		return JSON.stringify(r);
	} catch {
		return String(r);
	}
}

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
 * The path, plus the tool nodes hanging off it.
 *
 * `pathFor` walks parents only, and a turn's tool nodes are CHILDREN of the
 * assistant node that ended that turn — siblings of the next user message. So
 * the ancestor path never contains them: feeding `pathFor()` straight to
 * `buildHistory` silently sends prose only, which is the bug this whole module
 * exists to fix. Each assistant's tool children are inserted directly after it,
 * in the order they ran.
 */
export function historyNodes(pathNodes: HistoryNode[], allNodes: HistoryNode[]): HistoryNode[] {
	const onPath = new Set(pathNodes.map((n) => n.id));
	const toolsByParent = new Map<string, HistoryNode[]>();
	for (const n of allNodes) {
		if (n.role !== "tool" || !n.parentId || !onPath.has(n.parentId)) continue;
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

/**
 * Chronological wire messages for `nodes` (already the flattened ancestor path).
 *
 * Campus hangs a turn's tool nodes off the assistant node that ENDED that turn,
 * which is the reverse of how they were produced. The reconstruction is the real
 * chronology, which is also the shape the endpoint requires: the assistant
 * message that requested the tools, then one `tool` message per result, then the
 * assistant message carrying the answer.
 */
export function buildHistory(nodes: HistoryNode[], opts: HistoryOptions = {}): WireMessage[] {
	const budget = opts.budgetChars ?? DEFAULT_BUDGET_CHARS;
	const keepRecent = opts.keepRecentToolResults ?? DEFAULT_KEEP_RECENT;

	const onPath = new Set(nodes.map((n) => n.id));
	const toolsByParent = new Map<string, HistoryNode[]>();
	for (const n of nodes) {
		if (n.role !== "tool" || !n.parentId) continue;
		if (!onPath.has(n.parentId)) continue; // orphan: cannot be paired on the wire
		const list = toolsByParent.get(n.parentId) ?? [];
		list.push(n);
		toolsByParent.set(n.parentId, list);
	}

	const out: WireMessage[] = [];
	const resultSlots: { index: number; node: HistoryNode }[] = [];

	for (const n of nodes) {
		if (n.role === "tool") continue; // emitted with its parent below

		if (n.role === "user") {
			out.push({ role: "user", content: n.content || "" });
			continue;
		}
		if (n.role !== "assistant") continue;

		const calls = toolsByParent.get(n.id) ?? [];
		if (calls.length) {
			// 1. the request: an assistant message whose only job is the tool calls
			out.push({
				role: "assistant",
				content: "",
				tool_calls: calls.map((t) => ({
					id: callId(t.id),
					type: "function" as const,
					function: { name: t.tool || "tool", arguments: argsText(t) },
				})),
			});
			// 2. the results
			for (const t of calls) {
				out.push({ role: "tool", tool_call_id: callId(t.id), content: resultText(t) });
				resultSlots.push({ index: out.length - 1, node: t });
			}
			// 3. then whatever the model actually said
			if ((n.content || "").trim()) out.push({ role: "assistant", content: n.content });
			continue;
		}
		out.push({ role: "assistant", content: n.content || "" });
	}

	// Budget: mask the OLDEST results first. `keepRecent` is a FLOOR, not a
	// wall: a handful of huge reads can be the whole payload, and an exemption
	// that ignores their size silently blows the budget (one live session held
	// 1.17M chars in its newest 16 results). So keep the newest few, and if the
	// floor itself is over budget, give those up too, newest first kept last.
	let total = resultSlots.reduce((sum, s) => sum + out[s.index].content.length, 0);
	if (total > budget) {
		const oldestFirst = resultSlots.map((_, i) => i);
		const floor = Math.min(keepRecent, resultSlots.length);
		const maskAt = (slotIndex: number) => {
			const slot = resultSlots[slotIndex];
			const original = out[slot.index].content.length;
			const masked =
				`[tool result cleared to save context: ${slot.node.tool || "tool"}` +
				`(${argsText(slot.node)}) returned ${original} chars]`;
			out[slot.index].content = masked;
			total -= original - masked.length;
		};
		// pass 1: everything older than the floor
		for (const i of oldestFirst.slice(0, Math.max(0, resultSlots.length - floor))) {
			if (total <= budget) break;
			maskAt(i);
		}
		// pass 2: the floor itself, oldest of those first, never the last one
		for (let i = Math.max(0, resultSlots.length - floor); i < resultSlots.length - 1; i++) {
			if (total <= budget) break;
			maskAt(i);
		}
	}
	return out;
}

/**
 * How many characters of tool output this model can take.
 *
 * A 1M-token model can hold the whole trace; a small local one cannot, and
 * sending 2M chars to it fails the turn outright. ~4 chars/token, with room
 * reserved for the tool schemas (~19k chars), the system prompt and the answer.
 * Unknown models get the conservative default.
 */
export function budgetForModel(
	contextTokens: number | null | undefined,
	reserveChars = 60_000,
): number {
	if (!contextTokens || contextTokens <= 0) return DEFAULT_BUDGET_CHARS;
	// ~2 chars of tool output per token (JSON paths and punctuation tokenize
	// denser than prose), leaving half the window for schemas, system prompt,
	// answer and the model's own reasoning.
	const usable = contextTokens * 2 - reserveChars;
	return Math.max(20_000, Math.round(usable));
}
