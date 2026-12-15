import {
	createContext,
	useCallback,
	useContext,
	useEffect,
	useMemo,
	useRef,
	useState,
	type ReactNode,
} from "react";
import {
	streamChat,
	api,
	type ChatAttachment,
	type ChatServerSession,
} from "@/api/client";
import type { ViewContext } from "@/types";
import {
	capForCache,
	isTreeStale,
	sessionSignature,
	unionNodes,
} from "@/lib/chatMerge";
import { pathFor, rootBranches, tipOf } from "@/lib/chatTree";
import { budgetForModel, buildHistory, historyNodes, type WireMessage } from "@/lib/chatHistory";

/** Re-exported for the view, which imports it alongside the context. */
export { pathFor } from "@/lib/chatTree";

/** Chat message tree (Open WebUI-style): a flat node store linked by
 *  parentId/children. The visible conversation is the path from the root
 *  node to activeNodeId. Regenerating an assistant message forks the tree
 *  (new sibling); editing a user message rewinds (subtree deleted, re-sent).
 */
/** One step of an assistant turn, in canonical order: each contiguous
 *  reasoning run is a thought step; visible narration the model speaks
 *  between tool batches ("I'll check the assignments first") is a narration
 *  step; each tool call is a tool step. The final response content lives on
 *  the node itself, not in steps. */
export interface StepItem {
	kind: "thought" | "narration" | "tool";
	/** thought/narration: accumulated text for this segment */
	text?: string;
	/** tool: the tool name */
	tool?: string;
	args?: unknown;
	done?: boolean;
	result?: unknown;
}

export interface Citation {
	id: number;
	ref: string;
	label: string;
	excerpt?: string;
	page?: number | null;
	line?: number | null;
	courseId?: number | null;
	fileId?: number | null;
	nodeId?: number | null;
	kind?: string;
}

export interface MsgNode {
	id: string;
	parentId: string | null;
	children: string[];
	role: "user" | "assistant" | "tool";
	content: string;
	streaming?: boolean;
	thinking?: string;
	thinkingDone?: boolean;
	/** Mid-turn narration hidden from the UI + branch chips. */
	intermediate?: boolean;
	/** Ordered thought/tool steps of this turn (absent on pre-steps chats). */
	steps?: StepItem[];
	model?: string;
	tokens?: {
		prompt_tokens: number;
		completion_tokens: number;
		total_tokens: number;
	};
	tool?: string;
	args?: unknown;
	result?: unknown;
	done?: boolean;
	open?: boolean;
	attachments?: ChatAttachment[];
	citations?: Citation[];
	createdAt: number;
}

export interface ChatSession {
	id: string;
	/** Server row id once persisted (the client id NEVER changes — the stream
	 *  callbacks target it, so an id swap mid-stream would silently drop
	 *  every event that arrives after the swap). */
	serverId?: number;
	courseId: number;
	title: string;
	/** Per-session LLM model. NULL/undefined = inherit the current selection
	 *  (the model the user last picked). Stamped on first send. */
	model?: string | null;
	createdAt: number;
	updatedAt: number;
	nodes: MsgNode[];
	activeNodeId: string | null;
	/** False when this entry came from the server INDEX and its message tree has
	 *  not been fetched yet. Opening the session loads it. */
	nodesLoaded?: boolean;
	/** The server's `updatedAt` for this session as of the last index refresh,
	 *  so an open can tell whether its stored tree is worth re-fetching. */
	serverUpdatedAt?: number;
	/** Signature of the tree this device last PUSHED for this session.
	 *  Persisted with the cache: on a reload the save loop starts with an empty
	 *  fingerprint map, so without this every cached conversation looked
	 *  "changed" and was re-uploaded once per page load — and the server stamps
	 *  `updated_at` at save time, so the whole sidebar read "just now". */
	syncedSig?: string;
	/** The last server REVISION this device saw for the conversation. Freshness
	 *  is decided by comparing this to the index, never by comparing clocks:
	 *  each device stamps its own time, so a fast clock could keep one device's
	 *  cached tree "newer" than every later save from another device forever. */
	serverRev?: number;
	/** The index says the server has turns this device has not merged yet. The
	 *  tree is still painted; it is re-fetched when the session is opened. */
	nodesStale?: boolean;
	/** Message count from the index. Used to decide whether a conversation is
	 *  cheap enough to prefetch (a 3 MB chat costs more than the spinner). */
	nodeCount?: number;
}


export type ChatMsg = MsgNode;

export interface ChatSessionV2 {
	id: string;
	courseId: number;
	title: string;
	createdAt: number;
	updatedAt: number;
	messages: {
		role: "user" | "assistant" | "tool";
		content: string;
		streaming?: boolean;
		thinking?: string;
		thinkingDone?: boolean;
		intermediate?: boolean;
		tool?: string;
		args?: unknown;
		result?: unknown;
		done?: boolean;
		open?: boolean;
	}[];
}

interface ChatContextValue {
	sessions: ChatSession[];
	busy: boolean;
	lastCourseId: number | null;
	model: string | null;
	setModel: (m: string | null) => void;
	models: string[];
	contexts: Record<string, number>;
	pinned: string[];
	setPinned: (p: string[]) => void;
	setLastCourse: (c: number) => void;
	/** The content pages announce what the user is looking at, so a deictic
	 *  question ("explain this") can resolve to it. */
	publishView: (view: ViewContext) => void;
	sessionsFor: (courseId: number) => ChatSession[];
	activeFor: (courseId: number) => ChatSession | null;
	/** Ids whose message tree is being fetched (the list is an index now, so a
	 *  session's messages arrive after it is opened). */
	sessionsLoading: string[];
	/** Ids whose tree fetch failed. The view offers a retry. */
	sessionsFailed: string[];
	/** Fetch a conversation's messages if this device does not hold them. Safe
	 *  to call repeatedly; it no-ops when the tree is current. */
	ensureSessionLoaded: (sessionId: string) => void;
	/** Force a server read of one conversation, whatever this device believes.
	 *  Resolves when the fetch settles. Used by the pull-past-the-bottom refresh
	 *  and the retry button: after a sync mix-up the cached copy is exactly what
	 *  must not be trusted. */
	reloadSession: (sessionId: string) => Promise<void>;
	/** True once the server session list has loaded (or failed). Until then the
	 *  local cache is incomplete and callers should not guess. */
	serverReady: boolean;
	openSession: (courseId: number, sessionId: string) => void;
	setSessionModel: (sessionId: string, model: string | null) => void;
	newChat: (courseId: number) => void;
	renameSession: (sessionId: string, title: string) => void;
	deleteSession: (sessionId: string) => void;
	send: (
		courseId: number,
		text: string,
		attachments?: ChatAttachment[],
	) => boolean;
	/**
	 * Send typed text into the turn that is already running instead of starting
	 * a new one. Returns false when there is nothing to steer into.
	 */
	steer: (text: string) => boolean;
	/** What has been steered into the current turn, for the composer to show. */
	steers: { text: string; delivered: boolean }[];
	stop: () => void;
	regenerate: (sessionId: string, nodeId: string) => void;
	editMessage: (sessionId: string, nodeId: string, newText: string) => void;
	deleteMessage: (sessionId: string, nodeId: string) => void;
	setActiveBranch: (sessionId: string, nodeId: string) => void;
}

const STORAGE_KEY = "hc.chat.sessions.v3";
const V2_KEY = "hc.chat.sessions.v2";
const ACTIVE_KEY = "hc.chat.active";
const LAST_COURSE_KEY = "hc.chat.lastCourse";
const MODEL_KEY = "hc.chat.model";
const MAX_SESSIONS = 50;
/** How many neighbouring conversations to warm after the open chat is on
 *  screen. Small on purpose: the index exists so a device stops pulling history
 *  it may never read. */
const PREFETCH_MAX = 3;
/** Skip prefetching a single conversation bigger than this (node count from the
 *  index). Big chats are exactly the ones worth warming, but they are also the
 *  ones that measured 2-3 MB each, and warming one of those on a phone costs
 *  more than the spinner it saves. They load on open like any other.
 *  Measured on this data: 202 nodes = 3.2 MB, 96 nodes = 0.7 MB, 17 nodes =
 *  0.17 MB. A 300-node cap still admitted the 3.2 MB one. */
const PREFETCH_MAX_NODES = 150;
/** Total nodes warmed per view, so three medium chats cannot add up to a big
 *  one. ~250 nodes of recent history is well under a megabyte. */
const PREFETCH_TOTAL_NODES = 250;

function makeUuid(): string {
	if (typeof crypto !== "undefined" && crypto.randomUUID)
		return crypto.randomUUID();
	// secure-context-only; plain-HTTP LAN hosts skip SW registration
	return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
		const r = (Math.random() * 16) | 0;
		return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
	});
}

function makeSession(courseId: number): ChatSession {
	const id = makeUuid();
	return {
		id,
		courseId,
		title: "New chat",
		createdAt: Date.now(),
		updatedAt: Date.now(),
		nodes: [],
		activeNodeId: null,
	};
}

/**
 * Resolve the model to use for a turn. Preference order:
 *   1. the session's own stored model (stamped on first send),
 *   2. the currently-selected model in the picker,
 *   3. the first model the provider currently offers.
 * If the chosen model is no longer in the live list (removed/renamed by the
 * provider), fall back to the first available so we never 402.
 */
export function resolveTurnModel(
	session: ChatSession,
	selectedModel: string | null,
	live: string[],
): string | null {
	let effective = session.model || selectedModel || (live[0] ?? null);
	if (effective && live.length && !live.includes(effective)) {
		effective = live[0] ?? null;
	}
	return effective;
}

function migrateV2(raw: ChatSessionV2[]): ChatSession[] {
	return raw.map((s) => {
		const nodes: MsgNode[] = [];
		let lastUserOrAssistant: string | null = null;
		let lastAssistant: string | null = null;
		for (const m of s.messages) {
			const id = makeUuid();
			if (m.role === "user") {
				nodes.push({
					id,
					parentId: lastUserOrAssistant,
					children: [],
					role: "user",
					content: m.content,
					createdAt: Date.now(),
				});
				lastUserOrAssistant = id;
			} else if (m.role === "assistant") {
				nodes.push({
					id,
					parentId: lastUserOrAssistant,
					children: [],
					role: "assistant",
					content: m.content,
					thinking: m.thinking,
					thinkingDone: m.thinkingDone,
					intermediate: m.intermediate,
					createdAt: Date.now(),
				});
				lastUserOrAssistant = id;
				lastAssistant = id;
			} else if (m.role === "tool" && lastAssistant) {
				nodes.push({
					id,
					parentId: lastAssistant,
					children: [],
					role: "tool",
					content: "",
					tool: m.tool,
					args: m.args,
					result: m.result,
					done: m.done,
					open: m.open,
					createdAt: Date.now(),
				});
				const a = nodes.find((n) => n.id === lastAssistant);
				if (a) a.children.push(id);
			}
		}
		return {
			...s,
			nodes,
			activeNodeId: lastUserOrAssistant ?? null,
		};
	});
}

/** Zombie nodes are assistant messages whose stream died mid-turn (page
 *  reload/close before done) — they were persisted as 'Thinking…' forever.
 *  Normalize them so a reloaded chat never shows a spinner that never ends.
 *  A PARTIAL answer is flagged too: previously only an empty one got the
 *  warning, so a half-streamed reply was silently presented as complete. */
function normalizeZombies(s: ChatSession): ChatSession {
	let changed = false;
	const nodes = s.nodes.map((n) => {
		if (n.role !== "assistant") return n;
		if (n.streaming || (n.thinking && !n.thinkingDone)) {
			changed = true;
			const mark =
				"⚠ The response was interrupted before it finished — the page was " +
				"reloaded or closed mid-turn, so the stream never completed.";
			return {
				...n,
				streaming: false,
				thinkingDone: true,
				intermediate: false,
				content: n.content
					? `${n.content}\n\n---\n_${mark} The answer above is incomplete._`
					: `${mark} Try again.`,
			};
		}
		return n;
	});
	return changed ? { ...s, nodes } : s;
}

/** Clamp timestamps that were inflated into the future while the UTC-parse bug
 *  compounded (+one UTC offset per load/save round trip). Without this, cached
 *  sessions keep reading as "just now" on every load; the next save then writes
 *  the corrected value back to the server. */
function clampTimes(s: ChatSession): ChatSession {
	const now = Date.now();
	if (s.updatedAt <= now && s.createdAt <= now) return s;
	return {
		...s,
		updatedAt: Math.min(s.updatedAt, now),
		createdAt: Math.min(s.createdAt, now),
	};
}

/** When this conversation last saw activity, for display and ordering.
 *
 * The server's stamp wins whenever we have one. `updatedAt` is this device's
 * own clock, and it goes wrong in both directions: a bulk re-save once wrote
 * the same "now" onto every chat (the whole sidebar read "just now"), and a
 * device whose clock ran fast kept claiming its cached tree was newest. A
 * session that has never been saved has no server stamp, so it falls back to
 * the local clock — the only case where the local clock means anything.
 */
export function activityAt(s: { serverUpdatedAt?: number; updatedAt?: number }): number {
	return s.serverUpdatedAt || s.updatedAt || 0;
}

function loadSessions(): ChatSession[] {
	try {
		const raw = localStorage.getItem(STORAGE_KEY);
		if (raw) {
			return (JSON.parse(raw) as ChatSession[])
				.filter((s) => s.nodes.some((n) => n.role !== "tool"))
				.map(clampTimes)
				.map(normalizeZombies);
		}
		const v2 = localStorage.getItem(V2_KEY);
		if (v2) {
			const migrated = migrateV2(JSON.parse(v2) as ChatSessionV2[]);
			localStorage.setItem(
				STORAGE_KEY,
				JSON.stringify(migrated.map(stripUiFlags)),
			);
			return migrated.map(normalizeZombies);
		}
	} catch {
		/* ignore corrupt storage */
	}
	return [];
}

function stripUiFlags(s: ChatSession): ChatSession {
	return {
		...s,
		nodes: s.nodes.map(({ streaming: _s, open: _o, ...rest }) => rest),
	};
}

function persist(sessions: ChatSession[]): void {
	try {
		// only sessions with actual messages survive — 'New chat' drafts are
		// in-memory only and vanish on reload
		const real = sessions.filter((s) => s.nodes.some((n) => n.role !== "tool"));
		// Capped: all 86 sessions came to ~22 MB against a ~5 MB origin limit,
		// so setItem threw and the catch below swallowed it — the cache froze at
		// whatever snapshot last fit. Newest sessions are kept; the rest come
		// from the server on load anyway.
		const capped = capForCache(real.map(stripUiFlags));
		localStorage.setItem(STORAGE_KEY, JSON.stringify(capped));
	} catch {
		/* quota — keep in-memory */
	}
}

/** Collect a node's id + all descendant ids. */
function collectSubtree(nodes: MsgNode[], rootId: string): Set<string> {
	const out = new Set<string>([rootId]);
	const queue: (string | undefined)[] = [rootId];
	while (queue.length) {
		const cur = nodes.find((n) => n.id === queue.shift());
		for (const c of cur?.children ?? []) {
			if (!out.has(c)) {
				out.add(c);
				queue.push(c);
			}
		}
	}
	return out;
}

const ChatContext = createContext<ChatContextValue | null>(null);

export function ChatProvider({ children }: { children: ReactNode }) {
	const [sessions, setSessions] = useState<ChatSession[]>(loadSessions);
	const [activeMap, setActiveMap] = useState<Record<number, string>>(() => {
		try {
			return JSON.parse(localStorage.getItem(ACTIVE_KEY) || "{}") as Record<
				number,
				string
			>;
		} catch {
			return {};
		}
	});
	const [busy, setBusy] = useState(false);
	// Messages steered into the running turn. `delivered` flips when the server
	// echoes the steering event back, which means the model has actually read it.
	const [steers, setSteers] = useState<{ text: string; delivered: boolean }[]>([]);
	// Server id of the turn currently streaming: a steer has to reach that exact
	// conversation, and it is the only handle the server needs.
	const liveTurnServerId = useRef<number | null>(null);
	const [lastCourseId, setLastCourseId] = useState<number | null>(() => {
		try {
			const v = Number(localStorage.getItem(LAST_COURSE_KEY));
			return Number.isFinite(v) && v > 0 ? v : null;
		} catch {
			return null;
		}
	});
	const [model, setModelState] = useState<string | null>(() => {
		try {
			return localStorage.getItem(MODEL_KEY);
		} catch {
			return null;
		}
	});
	const [pinned, setPinnedState] = useState<string[]>([]);
	// Load pinned models from the server (cross-device) once on mount.
	useEffect(() => {
		api
			.chatPinnedGet()
			.then((d) => {
				if (d?.pinned?.length) setPinnedState(d.pinned);
			})
			.catch(() => {});
	}, []);
	// Live model list (for validation: a session's stored model may have been
	// removed from the provider — fall back to the first available before send).
	const [models, setModels] = useState<string[]>([]);
	const [contexts, setContexts] = useState<Record<string, number>>({});
	const modelsRef = useRef<string[]>([]);
	modelsRef.current = models;
	const modelRef = useRef<string | null>(model);
	modelRef.current = model;
	useEffect(() => {
		api
			.models()
			.then((d) => {
				if (d.models?.length) {
					setModels(d.models);
					if (d.contexts) setContexts(d.contexts);
					const cur = localStorage.getItem(MODEL_KEY);
					if (cur && !d.models.includes(cur)) {
						// selected model removed → reseed to first available (not null)
						setModelState(d.models[0] ?? null);
					} else if (!cur) {
						// Initial state: nothing selected yet → pick first available
						setModelState(d.models[0]);
					}
				} else if (d.contexts) {
					setContexts(d.contexts);
				}
			})
			.catch(() => {});
	}, []);
	const busyRef = useRef(false);
	// What the user has open, keyed by course. A ref, not state: this is
	// written on scroll and must never re-render the chat tree. It lives in
	// the provider — above the routes — because the content pane UNMOUNTS when
	// the chat goes fullscreen, which is exactly when "explain this" gets
	// asked. Keying by course means a hidden course tab (CourseKeeper keeps
	// them mounted) writes only its own slot and can never claim another
	// course's view.
	const viewRef = useRef<Map<number, ViewContext>>(new Map());
	// abort handle for the in-flight turn — stop() trips it
	const turnAbortRef = useRef<AbortController | null>(null);
	const serverReadyRef = useRef(false);
	// State twin of the ref: activeFor must RE-RENDER once the server list has
	// landed, so it can stop withholding the fallback.
	const [serverReady, setServerReady] = useState(false);
	const savingRef = useRef(false);
	const saveTimer = useRef<number | null>(null);
	const sessionsRef = useRef(sessions);
	sessionsRef.current = sessions;

	/** Parse a server datetime.
	 *
	 * The server stores `datetime('now')` — UTC with NO timezone suffix, e.g.
	 * "2026-09-24 22:39:42". `new Date("2026-09-24T22:39:42")` is read as
	 * LOCAL time, so this added a whole UTC offset (4h in Toronto) of error.
	 * Worse, the client sends the same value back in the next save and the
	 * server stores it verbatim, so the error COMPOUNDED on every load/save
	 * cycle — timestamps marched into the future until every session read as
	 * "just now" (and sidebar ordering by time became meaningless). Treat a
	 * suffix-less value as UTC, and clamp anything still in the future so
	 * already-inflated values heal instead of persisting. */
	function parseServerTime(s: string | null | undefined): number {
		if (!s) return NaN;
		const iso = String(s).replace(" ", "T");
		const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : `${iso}Z`;
		const t = Date.parse(zoned);
		if (!Number.isFinite(t)) return NaN;
		return Math.min(t, Date.now());
	}

/** Stable client id for a server-backed session.
	 *
	 * Must be DERIVED from the server id, not minted fresh. The active-session
	 * map (`activeMap`, persisted per course in localStorage) stores these ids,
	 * and a fresh uuid on every load never matched what was saved — so a reload
	 * lost your place and fell through to "most recently updated", which is how
	 * it reopened a DIFFERENT chat than the one you were reading. Deterministic
	 * here means a reload resolves to the same session.
	 *
	 * Deliberately not all-digits: mergeServerSessions treats a purely numeric
	 * client id as a legacy uuid→server-id leftover and replaces it. */
	const serverClientId = (serverId: number) => `server-${serverId}`;

	function toLocalSession(srv: ChatServerSession): ChatSession {
		const ts = parseServerTime(srv.updatedAt);
		return normalizeZombies({
			id: serverClientId(srv.id),
			serverId: srv.id,
			courseId: srv.courseId ?? 0,
			title: srv.title,
			model: srv.model ?? null,
			createdAt: Number.isFinite(ts) ? ts : Date.now(),
			updatedAt: Number.isFinite(ts) ? ts : Date.now(),
			nodes: (srv.nodes ?? []) as MsgNode[],
			activeNodeId: srv.activeNodeId ?? null,
			// A summary response carries no tree; the caller decides whether the
			// entry counts as loaded.
			nodesLoaded: srv.nodes !== undefined,
			serverUpdatedAt: Number.isFinite(ts) ? ts : undefined,
			serverRev: srv.rev,
			nodeCount: srv.nodeCount ?? (srv.nodes ? (srv.nodes as unknown[]).length : undefined),
		});
	}

	// Merge server sessions into local state. Nodes are UNIONED by id, so a
	// conversation never loses a turn to whichever device synced last; unknown
	// server sessions are adopted; client uuids stay stable; per-session title
	// and time follow the newer side, while the open branch stays local (it is
	// this device's UI state).
	// Keyed by SERVER id. The old code matched `byId.get(local.id)`
	// against these keys — local.id is a client uuid, never equal to a
	// numeric server id — so NO local session ever matched, and every
	// server session got appended as a fresh duplicate on EVERY reload.
	function mergeServerSessions(
		prev: ChatSession[],
		list: ChatServerSession[],
	): ChatSession[] {
		const byId = new Map(list.map((s) => [String(s.id), s]));
		const merged = prev.map((local) => {
			const key = local.serverId != null ? String(local.serverId) : local.id;
			const srv = byId.get(key);
			if (!srv) return local;
			byId.delete(key);
			// Never replace a session with a live stream in flight — its
			// streaming tree is newer than anything the server has.
			// (Belt-and-braces alongside the busyRef skip in the refetch
			// trigger: busyRef covers whole-turn streaming; this covers a
			// node still flagged streaming after the turn flag drops.)
			if (local.nodes.some((n) => n.streaming)) return local;
			const refreshed = toLocalSession(srv);
			// UNION, not a winner. This used to pick one whole copy — newer
			// timestamp first, then the node-count heuristic — so whichever
			// device looked newer replaced the other's tree and its turns
			// vanished from that screen. Each side now contributes the nodes
			// the other has never seen, so the two converge instead of fight.
			const serverNewer =
				(refreshed.updatedAt || 0) > (local.updatedAt || 0);
			// Keep a real client uuid stable (activeMap + in-flight streams
			// target it); reconcile numeric-id leftovers from the old
			// uuid→server-id promotion to a fresh uuid + serverId.
			const id = /^[0-9]+$/.test(local.id) ? makeUuid() : local.id;
			// An INDEX entry carries no tree. Updating `nodes` from it would
			// empty every chat that this device already holds, so the tree is
			// left alone and only the metadata moves — the fetch that fills it
			// happens when the session is opened.
			if (srv.nodes === undefined) {
				const srvTs = refreshed.serverUpdatedAt ?? 0;
				const knownTs = local.serverUpdatedAt ?? local.updatedAt ?? 0;
				// Freshness is the server's revision now. The old rule compared wall
				// clocks (`srvTs > knownTs + 2000`), and `knownTs` was a stamp this
				// device had written itself — so a device whose clock ran a few
				// seconds fast considered its own cached tree newer than every later
				// save from another device, permanently. That is the phone: it kept
				// receiving nothing from the desktop while the desktop received the
				// phone's turns, and a reload could not fix it because the stamp
				// lived in localStorage. A revision cannot be forged by a clock.
				// A device with no recorded revision (cache predates this) is
				// treated as behind whenever the server has written at all.
				const stale = isTreeStale({
					localRev: local.serverRev,
					serverRev: srv.rev,
					localUpdatedAt: knownTs,
					serverUpdatedAt: srvTs,
				});
				return {
					...local,
					id,
					title: serverNewer ? refreshed.title || local.title : local.title,
					model: local.model ?? refreshed.model ?? null,
					createdAt: local.createdAt || refreshed.createdAt,
					updatedAt: Math.max(local.updatedAt || 0, refreshed.updatedAt || 0),
					serverUpdatedAt: srvTs || local.serverUpdatedAt,
					serverRev: srv.rev ?? local.serverRev,
					// The server has turns this device has not seen: re-fetch when
					// it is opened, but keep painting what we have until then.
					nodesStale: local.nodesStale || stale,
				};
			}
			return {
				...local,
				id,
				title: serverNewer ? refreshed.title || local.title : local.title,
				model: local.model ?? refreshed.model ?? null,
				createdAt: local.createdAt || refreshed.createdAt,
				updatedAt: Math.max(local.updatedAt || 0, refreshed.updatedAt || 0),
				nodes: unionNodes(local.nodes, refreshed.nodes),
				// The open branch is this device's UI state: never adopt the
				// other device's and jump the reader somewhere else.
				activeNodeId: local.activeNodeId ?? refreshed.activeNodeId ?? null,
				nodesLoaded: true,
				nodesStale: false,
				serverRev: srv.rev ?? local.serverRev,
				serverUpdatedAt: Math.max(
					local.serverUpdatedAt ?? 0,
					refreshed.serverUpdatedAt ?? 0,
				) || undefined,
			};
		});
		for (const srv of byId.values()) {
			const adopted = toLocalSession(srv);
			// Unknown to this device. From the index it arrives as a title with
			// no tree; opening it fetches the messages.
			merged.push(
				srv.nodes === undefined
					? { ...adopted, nodes: [], nodesLoaded: false }
					: { ...adopted, nodesLoaded: true },
			);
		}
		return merged;
	}

	// Trust what this device already pushed, before the first save tick.
	//
	// `syncedRef` is in-memory, so a reload started it empty and the save loop
	// treated every cached conversation as "changed" — one PUT each, every page
	// load. The server stamps `updated_at` from its own clock, so a browsing
	// session rewrote the timestamps of chats nobody had touched and the whole
	// sidebar read "just now". A session is only trusted when its cached
	// signature still matches the stored `syncedSig`, so genuine offline edits
	// (and anything normalization altered) are still pushed.
	useEffect(() => {
		for (const s of sessionsRef.current) {
			if (s.serverId == null || !s.syncedSig) continue;
			if (sessionSignature(s) !== s.syncedSig) continue;
			syncedRef.current.set(s.serverId, { sig: s.syncedSig, rev: s.serverRev });
		}
		// Mount only: this is the baseline of the cache we loaded.
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, []);

	// Load server-side sessions once on mount (source of truth; localStorage is
	// only an offline cache now).
	// The INDEX, not the trees. Fetching every tree up front measured 42.6 MB
	// for 75 sessions and 13.4 MB for a single course — a phone had to pull a
	// whole course's history before it could paint one chat. The index is 15 KB
	// and each session's messages are fetched when it is opened.
	useEffect(() => {
		let cancelled = false;
		api
			.chatSessions(undefined, undefined, true)
			.then((list) => {
				if (cancelled) return;
				setSessions((prev) => mergeServerSessions(prev, list));
			})
			.catch((e) => {
				console.error("[chat-sync] index load failed:", e);
			})
			.finally(() => {
				if (!cancelled) {
					serverReadyRef.current = true;
					setServerReady(true);
				}
			});
		return () => {
			cancelled = true;
		};
	}, []);

	const refetchInFlight = useRef(false);
	const lastRefetchRef = useRef(0);

	// Cross-device refetch: the index is cheap enough to pull on every return to
	// the tab, so a chat started on the phone shows up on the desktop within
	// seconds instead of a page reload. Trees are NOT pulled here; the open
	// session is refreshed separately when the index says it moved.
	useEffect(() => {
		const maybeRefetch = () => {
			if (document.hidden) return;
			if (!serverReadyRef.current) return;
			if (busyRef.current) return;
			if (refetchInFlight.current) return;
			if (Date.now() - lastRefetchRef.current < 30_000) return;
			lastRefetchRef.current = Date.now();
			refetchInFlight.current = true;
			// No `since` here any more: the index is 15 KB for the whole
			// history, so the delta machinery (and its clock/zone pitfalls) buys
			// nothing, while a missed delta silently pins a device to a stale
			// list. The tree fetch is what the delta was protecting against.
			api
				.chatSessions(undefined, undefined, true)
				.then((list) => {
					setSessions((prev) => mergeServerSessions(prev, list));
				})
				.catch((e) => {
					console.error("[chat-sync] index refresh failed:", e);
				})
				.finally(() => {
					refetchInFlight.current = false;
				});
		};
		const onVis = () => {
			if (!document.hidden) maybeRefetch();
		};
		document.addEventListener("visibilitychange", onVis);
		window.addEventListener("focus", maybeRefetch);
		// Returning to the tab is not the only way the server moves on: a phone
		// can stay in the foreground for an hour while the desktop writes. A
		// light poll of the index (15 KB, throttled to one per 30 s by the guard
		// above, skipped while a turn streams) keeps the chat on screen current
		// without another gesture. "Mostly in sync unless I touch it" was the
		// behaviour that made the phone feel broken.
		const poll = window.setInterval(maybeRefetch, 45_000);
		return () => {
			window.clearInterval(poll);
			document.removeEventListener("visibilitychange", onVis);
			window.removeEventListener("focus", maybeRefetch);
		};
	}, []);

	// Once the turn is over the steered texts live on the answer node, so the
	// composer's transient list has done its job.
	useEffect(() => {
		if (!busy) {
			liveTurnServerId.current = null;
			if (steers.length) setSteers([]);
		}
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [busy]);

	// Debounced save: every change pushes the tree to the server.
	useEffect(() => {
		if (!serverReadyRef.current) return;
		// Max wait, not just a debounce. Every token changes `sessions`, and
		// clearing then re-arming a 900 ms timer on each change meant the save
		// never fired while an answer was arriving — so a mid-answer reload lost
		// the question and the partial answer with it. Past MAX_SAVE_WAIT the
		// pending save goes out regardless of the incoming stream.
		const MAX_SAVE_WAIT = 4000;
		const now = Date.now();
		if (!dirtySinceRef.current) dirtySinceRef.current = now;
		const waited = now - dirtySinceRef.current;
		const delay = waited >= MAX_SAVE_WAIT ? 0 : Math.min(900, MAX_SAVE_WAIT - waited);
		if (saveTimer.current) window.clearTimeout(saveTimer.current);
		saveTimer.current = window.setTimeout(() => {
			dirtySinceRef.current = 0;
			void saveSessions();
		}, delay);
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [sessions]);

	// What this device last pushed, per server session: a cheap fingerprint for
	// "did anything change", so an unchanged session is never re-uploaded.
	const syncedRef = useRef(new Map<number, { sig: string; rev?: number }>());
	// Node ids this device deliberately removed, per server session, until a
	// save has told the server about them.
	//
	// Deletions used to be DERIVED: diff what this device last pushed against
	// what it has now. That baseline only exists once a save or a fetch has
	// happened, and after a reload a cached session is never fetched, so the
	// diff was empty and the delete was simply not sent: the message vanished
	// from the screen, stayed on the server, and came back on the next load —
	// along with the re-parented children, which left the conversation forked.
	// Naming the ids at the moment they are removed makes the intent explicit
	// and independent of what this browser happens to remember.
	const deletedRef = useRef(new Map<number, Set<string>>());
	/** Name nodes this device removed, so the next save tells the server. */
	const recordDeletions = useCallback(
		(serverId: number | null | undefined, ids: Iterable<string>) => {
			if (serverId == null) return; // never stored: nothing to remove
			let gone = deletedRef.current.get(serverId);
			if (!gone) {
				gone = new Set<string>();
				deletedRef.current.set(serverId, gone);
			}
			for (const id of ids) gone.add(id);
		},
		[],
	);
	// When the oldest unsaved change happened, for the max-wait save below.
	const dirtySinceRef = useRef(0);

	async function saveSessions(): Promise<void> {
		if (savingRef.current) return;
		savingRef.current = true;
		const markSynced = (serverId: number, s: ChatSession) => {
			const sig = sessionSignature(s);
			// Persisted with the session so the next page load knows this tree is
			// already on the server (see the seeding effect below).
			s.syncedSig = sig;
			syncedRef.current.set(serverId, {
				sig,
				rev: s.serverRev,
			});
		};
		try {
			for (const s of sessionsRef.current) {
				if (s.nodes.length === 0) continue; // never persist empty drafts
				// An index placeholder has no tree yet. Saving it would PUT an
				// empty conversation over a real one, so a session whose messages
				// were never fetched is not this device's to write.
				if (s.nodesLoaded === false) continue;
				// Only what actually changed goes up. This loop used to re-PUT
				// every session on every tick, which is how a phone holding a
				// nine-day-old copy rewrote chats it had never opened — five
				// sessions in this database still share one identical
				// updated_at because of it.
				const sig = sessionSignature(s);
				const prev = s.serverId != null ? syncedRef.current.get(s.serverId) : undefined;
				const gone = s.serverId != null
					? deletedRef.current.get(s.serverId)
					: undefined;
				if (prev && prev.sig === sig && !gone?.size) continue;
				const payload = {
					title: s.title,
					nodes: stripUiFlags(s).nodes,
					activeNodeId: s.activeNodeId,
					model: s.model ?? null,
					// Node ids this device deliberately dropped (delete-message and
					// edit-and-resend's pruned descendants). The server removes ONLY
					// these, so a save can never shrink a tree by accident.
					deletedNodeIds: gone ? [...gone] : [],
					// the true per-session activity time — the server adopts it as
					// updated_at instead of stamping its own (bulk re-saves used to
					// clobber every session's time with the same value). Clamped:
					// a future value would be written verbatim and feed the drift
					// that made everything read as "just now".
					updatedAt: Math.min(s.updatedAt || Date.now(), Date.now()),
				};
				if (s.serverId != null) {
					try {
						const saved = await api.chatSessionSave(s.serverId, payload);
						// Record what this device is now current AS, from the server's
						// own answer. `payload.updatedAt` was the local clock, which is
						// no longer what the column holds.
						if (saved.rev != null) s.serverRev = saved.rev;
						s.serverUpdatedAt = saved.updatedAt
							? parseServerTime(saved.updatedAt)
							: payload.updatedAt;
						deletedRef.current.delete(s.serverId);
						markSynced(s.serverId, s);
					} catch (e) {
						if (e instanceof Error && e.message.startsWith("404")) {
							// server forgot this session (DB reset, deleted
							// elsewhere, stale cache) — drop the dead id so the
							// next tick re-creates it, and keep saving the rest
							// of the batch instead of 404-spamming every tick.
							syncedRef.current.delete(s.serverId);
							deletedRef.current.delete(s.serverId);
							setSessions((ss) =>
								ss.map((x) =>
									x.id === s.id ? { ...x, serverId: undefined } : x,
								),
							);
							continue;
						}
						throw e;
					}
				} else {
					// Create ONCE, then remember it immediately — including on
					// the loop's own object and on sessionsRef, which is what
					// the NEXT save tick reads. Relying on setSessions alone
					// left a window where the id existed in React state but not
					// in the ref, so a later tick saw no serverId and created
					// ANOTHER server session; one chat accumulated ten identical
					// rows that way. `courseId || null` also stops a no-course
					// chat sending 0, which is not a valid course foreign key.
					//
					// `s.id` is the client uuid and it is the create's identity:
					// the same key always resolves to the same server row, so a
					// device that lost its server id (capped cache, restored
					// backup, failed save) adopts the existing conversation
					// instead of making a second copy of it.
					const created = await api.chatSessionCreate(
						s.courseId || null,
						s.title,
						s.id,
					);
					s.serverId = created.id;
					if (created.rev != null) s.serverRev = created.rev;
					s.serverUpdatedAt = created.updatedAt
						? parseServerTime(created.updatedAt)
						: Date.now();
					sessionsRef.current = sessionsRef.current.map((x) =>
						x.id === s.id ? { ...x, serverId: created.id } : x,
					);
					setSessions((ss) =>
						ss.map((x) => (x.id === s.id ? { ...x, serverId: created.id } : x)),
					);
					const first = await api.chatSessionSave(created.id, payload);
					if (first.rev != null) s.serverRev = first.rev;
					markSynced(created.id, s);
				}
			}
		} catch (e) {
			console.error("[chat-sync] save failed:", e);
		} finally {
			savingRef.current = false;
		}
	}

	useEffect(() => {
		// localStorage is a cache now; don't hammer it on every token while a
		// stream is running (the server gets the live tree instead).
		//
		// `busy` is a DEPENDENCY, not just a guard. A turn's final state change
		// lands while busy is still true, so it was skipped by the ref check and
		// never re-persisted — `sessions` doesn't change again afterwards. The
		// cache was therefore systematically one turn behind, so a reload
		// rendered a chat that stopped partway and then filled in the rest.
		if (busy) return;
		persist(sessions);
	}, [sessions, busy]);

	// Persist the active session per course so a reload reopens the same chat
	// instead of starting a fresh one.
	useEffect(() => {
		try {
			localStorage.setItem(ACTIVE_KEY, JSON.stringify(activeMap));
		} catch {
			/* ignore */
		}
	}, [activeMap]);

	const setLastCourse = useCallback((courseId: number) => {
		setLastCourseId(courseId);
		try {
			localStorage.setItem(LAST_COURSE_KEY, String(courseId));
		} catch {
			/* quota/security — non-fatal */
		}
	}, []);

	/** Publish what is on screen. Called by the content pages; the value is read
	 *  at send time, so it must survive the publisher unmounting. */
	const publishView = useCallback((view: ViewContext) => {
		viewRef.current.set(view.courseId, view);
	}, []);

	const setModel = useCallback((m: string | null) => {
		setModelState(m);
		try {
			if (m) localStorage.setItem(MODEL_KEY, m);
			else localStorage.removeItem(MODEL_KEY);
		} catch {
			/* ignore */
		}
	}, []);

	const setSessionModel = useCallback(
		(sessionId: string, m: string | null) => {
			setSessions((ss) =>
				ss.map((s) =>
					s.id === sessionId ? { ...s, model: m, updatedAt: Date.now() } : s,
				),
			);
			// keep global picker in sync so pill reflects what will be used next
			setModel(m);
		},
		[setModel],
	);

	const setPinned = useCallback((p: string[]) => {
		const next = [...new Set(p)];
		setPinnedState(next);
		api
			.chatPinnedPut(next)
			.catch((e) => console.error("[chat-pinned] save failed:", e));
	}, []);

	const sessionsFor = useCallback(
		(courseId: number) => sessions.filter((s) => s.courseId === courseId),
		[sessions],
	);

	const activeFor = useCallback(
		(courseId: number) => {
			const id = activeMap[courseId];
			// '' = explicit empty-chat state (New chat pressed) — show the blank
			// screen instead of falling back to the most recent session
			if (id === "") return null;
			// Match the stored id against the client id AND the server id.
			// activeMap is persisted per course in localStorage, so it can hold an
			// id written by an older build: a bare uuid (which matches no session,
			// ever) or a legacy all-digits server id. Matching only `s.id` made
			// those fall through to the "most recently updated" guess below — the
			// exact path that reopened a DIFFERENT chat on reload and then
			// corrected itself a moment later.
			const found = id
				? (sessions.find((s) => s.id === id) ??
					sessions.find((s) => String(s.serverId) === id))
				: undefined;
			if (found) return found;
			// Before the server list lands, `sessions` is only this device's
			// localStorage cache — a fallback guess here picked the wrong chat,
			// painted it, and then jumped to the right one when the server
			// replied. Wait instead of guessing.
			if (!serverReady) return null;
			// stale/missing active (e.g. after an id promotion) — fall back to the
			// most recently updated session for the course instead of a blank chat
			return (
				sessions
					.filter((s) => s.courseId === courseId)
					.sort((a, b) => activityAt(b) - activityAt(a))[0] ?? null
			);
		},
		[sessions, activeMap, serverReady],
	);

	// Which sessions have a tree fetch in flight, so the view can show "loading"
	// instead of an empty chat while the messages arrive.
	const [loadingIds, setLoadingIds] = useState<string[]>([]);
	const [failedIds, setFailedIds] = useState<string[]>([]);
	const loadingRef = useRef<Set<number>>(new Set());
	// Session ids whose tree is already in memory. `sessions` reaches this
	// component on the next render, so two triggers (the click and the effect
	// that follows the active-session change) both read the pre-load state and
	// fetched the same chat twice — 373 KB twice in a measured run.
	const loadedRef = useRef<Set<string>>(new Set());
	const setLoading = useCallback((id: string, on: boolean) => {
		setLoadingIds((prev) =>
			on
				? prev.includes(id)
					? prev
					: [...prev, id]
				: prev.filter((x) => x !== id),
		);
	}, []);
	const setFailed = useCallback((id: string, on: boolean) => {
		setFailedIds((prev) =>
			on
				? prev.includes(id)
					? prev
					: [...prev, id]
				: prev.filter((x) => x !== id),
		);
	}, []);

	/**
	 * Fetch one conversation's message tree.
	 *
	 * The list is an index now, so this is the ONLY thing that pulls messages.
	 * It runs when a session is opened (click, restored active chat) and when
	 * the index says the server has moved on. Cheap enough to call defensively:
	 * it returns immediately for a session that is loaded and not stale.
	 */
	const ensureLoaded = useCallback(
		async (sessionId: string, force = false) => {
			const s = sessionsRef.current.find((x) => x.id === sessionId);
			// A draft with no server row has nothing to fetch.
			if (!s || s.serverId == null) return;
			// `force` skips the freshness verdict on purpose: the pull-to-refresh
			// gesture exists for the case where this device's belief about what it
			// already holds is exactly what went wrong.
			if (!force) {
				// Already have the tree and the index has not reported a newer one.
				// `loadedRef` covers the render gap: state still says "not loaded"
				// for a moment after a fetch resolves.
				if (loadedRef.current.has(sessionId) && !s.nodesStale) return;
				if (s.nodesLoaded !== false && !s.nodesStale) return;
			}
			if (loadingRef.current.has(s.serverId)) return;
			loadingRef.current.add(s.serverId);
			setLoading(sessionId, true);
			setFailed(sessionId, false);
			try {
				const srv = await api.chatSessionGet(s.serverId);
				const ts = parseServerTime(srv.updatedAt);
				const fetched = (srv.nodes ?? []) as MsgNode[];
				const fetchedIds = new Set(fetched.map((n) => n.id));
				loadedRef.current.add(sessionId);
				setSessions((ss) =>
					ss.map((x) => {
						if (x.id !== sessionId) return x;
						// A live stream owns this tree; a fetch that lands mid-turn
						// would paint over tokens the server has not stored yet.
						if (x.nodes.some((n) => n.streaming)) return x;
						// Union, not replace: this device may hold turns the
						// server has not been told about yet.
						const nodes =
							x.nodesLoaded === false
								? fetched
								: unionNodes(x.nodes, fetched);
						// Never keep a pointer at a node this tree does not contain.
						// The transcript is that node's ancestor chain, so a
						// dangling id draws an empty conversation even though the
						// messages arrived (the server repairs its copy; a browser
						// holding the old pointer has to repair its own).
						const known = new Set(nodes.map((n) => n.id));
						const activeNodeId =
							x.activeNodeId && known.has(x.activeNodeId)
								? x.activeNodeId
								: (srv.activeNodeId ?? null);
						const next: ChatSession = {
							...x,
							nodes,
							activeNodeId,
							title: srv.title || x.title,
							model: x.model ?? srv.model ?? null,
							updatedAt: Math.max(
								x.updatedAt || 0,
								Number.isFinite(ts) ? ts : 0,
							),
							nodesLoaded: true,
							nodesStale: false,
							serverRev: srv.rev ?? x.serverRev,
							serverUpdatedAt: Number.isFinite(ts)
								? ts
								: x.serverUpdatedAt,
						};
						// What we just downloaded is already ON the server, so do not
						// hand it straight back: without this, opening a chat and
						// every prefetched chat were each re-uploaded once (a 1.3 MB
						// PUT for a chat nobody had edited). Only safe when the
						// server's copy covers every local node — otherwise a turn
						// this device has not managed to save would be treated as
						// synced and never pushed.
						if (s.serverId != null && x.nodes.every((n) => fetchedIds.has(n.id))) {
							const sig = sessionSignature(next);
							next.syncedSig = sig;
							syncedRef.current.set(s.serverId, {
								sig,
								rev: next.serverRev,
							});
						}
						return next;
					}),
				);
			} catch (e) {
				console.error("[chat-sync] session load failed:", e);
				// Leave `nodesLoaded` alone so the next open retries rather than
				// showing a permanently empty chat; the id is recorded so the
				// view can offer a retry instead of spinning forever.
				setFailed(sessionId, true);
			} finally {
				loadingRef.current.delete(s.serverId);
				setLoading(sessionId, false);
			}
		},
		[setLoading, setFailed],
	);

	/** Force a server read of one conversation and resolve when it settles.
	 *
	 * The gesture that calls this is the user saying "I do not believe this
	 * screen", so the freshness verdict is skipped entirely: after a sync
	 * mix-up the cached copy is exactly what must not be trusted, and its
	 * "already loaded" flag is cleared before the fetch.
	 */
	const reloadSession = useCallback(
		async (sessionId: string) => {
			loadedRef.current.delete(sessionId);
			await ensureLoaded(sessionId, true);
		},
		[ensureLoaded],
	);

	// Load the tree for the chat that is on screen. The index paints the list
	// immediately; this is what makes a reload land back on the conversation the
	// user was reading, messages and all.
	useEffect(() => {
		if (!serverReady || lastCourseId == null) return;
		const s = activeFor(lastCourseId);
		if (s) void ensureLoaded(s.id);
	}, [serverReady, lastCourseId, activeFor, ensureLoaded]);

	// Ids already prefetched (or being prefetched) in this tab, so the effect
	// below does not re-queue them on every state change. The COUNT matters as
	// much as the set: every completed prefetch changes `sessions`, which re-runs
	// the effect, so a set alone let it walk the whole course — it warmed ten
	// conversations (~15 MB) before this budget existed.
	const prefetchedRef = useRef<Set<string>>(new Set());
	const prefetchBudget = useRef<{ key: string; started: number }>({
		key: "",
		started: 0,
	});

	// PREFETCH the chats you are most likely to open next, so switching between
	// conversations is instant instead of showing a spinner.
	//
	// Bounded on purpose: only the current course, only the few most recent
	// conversations it has, only after the open chat is on screen, never while a
	// turn is streaming, not at all when the browser says the connection is
	// metered (`saveData`), and never a single oversized chat. The whole point of
	// the index was to stop pulling history a device may never read; prefetching
	// the likely-next few is the line between "instant" and eager loading again.
	useEffect(() => {
		if (!serverReady || busy || lastCourseId == null) return;
		const active = activeFor(lastCourseId);
		// Wait until the chat on screen has its messages: it is the one the user
		// is looking at, and prefetch must never compete with it.
		if (!active || active.nodesLoaded === false) return;
		const conn = (navigator as unknown as { connection?: { saveData?: boolean } })
			.connection;
		if (conn?.saveData) return;

		// The budget belongs to the chat being read: opening a different chat
		// earns a fresh one, re-rendering the same one does not.
		const key = `${lastCourseId}:${active.id}`;
		if (prefetchBudget.current.key !== key) {
			prefetchBudget.current = { key, started: 0 };
		}
		if (prefetchBudget.current.started >= PREFETCH_MAX) return;

		let cancelled = false;
		const PRE = 700; // let the open chat settle first
		const timer = window.setTimeout(() => {
			if (cancelled) return;
			const budget = PREFETCH_MAX - prefetchBudget.current.started;
			if (budget <= 0) return;
			const queue = sessionsFor(lastCourseId)
				.filter((s) => s.id !== active.id)
				.filter((s) => s.serverId != null)
				.filter((s) => s.nodesLoaded === false || s.nodesStale)
				.filter((s) => !prefetchedRef.current.has(s.id))
				.filter((s) => (s.nodeCount ?? 0) <= PREFETCH_MAX_NODES)
				.sort((a, b) => activityAt(b) - activityAt(a))
				.slice(0, budget);
			void (async () => {
				let nodesBudget = PREFETCH_TOTAL_NODES;
				for (const s of queue) {
					if (cancelled) return;
					const size = s.nodeCount ?? 0;
					// Never let the sum of "small enough" chats add up to a big one.
					if (size > nodesBudget) continue;
					nodesBudget -= size;
					prefetchedRef.current.add(s.id);
					prefetchBudget.current.started += 1;
					await ensureLoaded(s.id);
				}
			})();
		}, PRE);
		return () => {
			cancelled = true;
			window.clearTimeout(timer);
		};
	}, [serverReady, busy, lastCourseId, activeFor, sessionsFor, ensureLoaded]);

	// The index refresh runs on focus; if the OPEN chat moved on the server,
	// pull its tree so the reader is not looking at a version that ended two
	// turns ago.
	useEffect(() => {
		if (!serverReady || lastCourseId == null) return;
		const s = activeFor(lastCourseId);
		if (s?.nodesStale) void ensureLoaded(s.id);
	}, [sessions, serverReady, lastCourseId, activeFor, ensureLoaded]);

	const openSession = useCallback(
		(courseId: number, sessionId: string) => {
			setActiveMap((m) => ({ ...m, [courseId]: sessionId }));
			// Opening a chat is what fetches its messages now.
			void ensureLoaded(sessionId);
			// Seed the selector with this session's stored model (or keep the
			// current selection if it has none yet). Picking a different model
			// updates the selector immediately but only writes to the session on
			// send — so reopening a chat restores the model it was last sent with.
			const s = sessionsRef.current.find((x) => x.id === sessionId);
			if (s?.model) setModelState(s.model);
			else if (s && s.model === null) setModelState((cur) => cur); // no-op; inherit current
		},
		[ensureLoaded],
	);

	const newChat = useCallback((courseId: number) => {
		// Reset to the EMPTY chat state without creating a session — the session
		// materializes on the first message (send creates it inline). Empty
		// 'New chat' drafts no longer accumulate in memory or the session list.
		setActiveMap((m) => ({ ...m, [courseId]: "" }));
	}, []);

	const deleteSession = useCallback((sessionId: string) => {
		const srv = sessionsRef.current.find((s) => s.id === sessionId);
		if (srv?.serverId != null) {
			api
				.chatSessionDelete(srv.serverId)
				.catch((e) => console.error("[chat-sync] delete failed:", e));
		}
		setSessions((ss) => ss.filter((s) => s.id !== sessionId));
		setActiveMap((m) => {
			const next: Record<number, string> = {};
			for (const [k, v] of Object.entries(m))
				if (v !== sessionId) next[Number(k)] = v;
			return next;
		});
	}, []);

	const renameSession = useCallback((sessionId: string, title: string) => {
		const clean = title.trim().slice(0, 80) || "New chat";
		setSessions((ss) =>
			ss.map((s) =>
				s.id === sessionId ? { ...s, title: clean, updatedAt: Date.now() } : s,
			),
		);
	}, []);

	const patchNode = useCallback(
		(sid: string, nid: string, fn: (n: MsgNode) => MsgNode) => {
			setSessions((ss) =>
				ss.map((s) =>
					s.id !== sid
						? s
						: {
								...s,
								updatedAt: Date.now(),
								nodes: s.nodes.map((n) => (n.id === nid ? fn(n) : n)),
							},
				),
			);
		},
		[],
	);

	const setActiveNode = useCallback((sid: string, nid: string) => {
		setSessions((ss) =>
			ss.map((s) =>
				s.id !== sid ? s : { ...s, updatedAt: Date.now(), activeNodeId: nid },
			),
		);
	}, []);

	/** Stream one turn into a new assistant child of userNodeId. */
	const streamTurn = useCallback(
		(
			sid: string,
			userNodeId: string,
			message: string,
			courseId: number | null,
			history: WireMessage[],
			attachments: ChatAttachment[] = [],
			model?: string | null,
			serverId?: number | null,
			// Node ids the server needs to store this turn itself (see the
			// chat endpoint): the parent the user message hangs off, and the id
			// this turn's reply will use.
			parentNodeId?: string | null,
			assistantNodeId?: string | null,
			budgetChars?: number | null,
		) => {
			let assistantId: string | null = null;
			let assistantActivated = false;
			let turnThinking = "";
			let receivedDone = false;
			// ordered thought/tool steps of this turn — each contiguous reasoning
			// run is a thought step; each tool call is a tool step
			let steps: StepItem[] = [];
			let openThought = -1;
			// content tokens since the last tool boundary: until a tool_start
			// arrives they are the model's VISIBLE NARRATION ("I'll check the
			// assignments first"), not the final answer — flushed to a narration
			// step (and removed from content) when the tool begins
			let narrationBuf = "";
			const ac = new AbortController();
			turnAbortRef.current = ac;
			const closeThought = () => {
				openThought = -1;
			};
			const ensureThought = () => {
				if (openThought === -1) {
					steps = [...steps, { kind: "thought", text: "" }];
					openThought = steps.length - 1;
				}
			};
			const patchSteps = (id: string) =>
				patchNode(sid, id, (n) => ({ ...n, steps }));
			const ensureAssistant = (seedThinking?: string): string => {
				if (assistantId) {
					// A pre-minted node may exist without being active: it is
					// appended up front so the server can address it, but it only
					// joins the visible path once there is something to show.
					if (!assistantActivated) {
						assistantActivated = true;
						setActiveNode(sid, assistantId);
					}
					return assistantId;
				}
				assistantId = makeUuid();
				appendNode(sid, {
					id: assistantId,
					parentId: userNodeId,
					children: [],
					role: "assistant",
					content: "",
					streaming: true,
					thinking: seedThinking ?? "",
					thinkingDone: false,
					steps: [],
					createdAt: Date.now(),
				});
				assistantActivated = true;
				setActiveNode(sid, assistantId);
				return assistantId;
			};
			const appendNode = (s: string, node: MsgNode) => {
				setSessions((ss) =>
					ss.map((x) => {
						if (x.id !== s) return x;
						const nodes = node.parentId
							? x.nodes.map((n) =>
									n.id === node.parentId
										? { ...n, children: [...n.children, node.id] }
										: n,
								)
							: x.nodes;
						return { ...x, updatedAt: Date.now(), nodes: [...nodes, node] };
					}),
				);
			};
			// Mint the reply's node id up front and hand it to the server, which
			// writes the answer itself under this id. The save used to be the
			// browser's job alone, so a cut stream, a closed tab or a locked
			// phone left the turn in a ledger nothing read.
			if (assistantNodeId) {
				appendNode(sid, {
					id: assistantNodeId,
					parentId: userNodeId,
					children: [],
					role: "assistant",
					content: "",
					streaming: true,
					thinking: "",
					thinkingDone: false,
					steps: [],
					createdAt: Date.now(),
				});
				assistantId = assistantNodeId;
			}
			// remember which server conversation this turn belongs to, so the
			// composer can steer it while it streams
			liveTurnServerId.current = serverId ?? null;
			void streamChat(
				message,
				courseId,
				(event, data) => {
					const d = data as Record<string, unknown>;
					if (event === "reasoning") {
						turnThinking += (d.text as string) ?? "";
						const id = ensureAssistant();
						ensureThought();
						const chunk = (d.text as string) ?? "";
						steps = steps.map((s, i) =>
							i === openThought ? { ...s, text: (s.text ?? "") + chunk } : s,
						);
						patchNode(sid, id, (n) => ({
							...n,
							thinking: (n.thinking ?? "") + chunk,
							steps,
						}));
					} else if (event === "token") {
						const id = ensureAssistant(turnThinking || undefined);
						closeThought();
						const chunk = (d.text as string) ?? "";
						narrationBuf += chunk;
						patchNode(sid, id, (n) => ({
							...n,
							content: n.content + chunk,
							thinking: turnThinking || n.thinking,
							thinkingDone: n.thinking ? true : n.thinkingDone,
							// tool_start hid this node as mid-turn narration — real content
							// tokens mean the answer is back, so show it again
							intermediate: false,
							steps,
						}));
					} else if (event === "steering") {
						// the running turn has picked this up: the model will see it on
						// its next step, so mark it delivered in the composer
						const txt = (d.text as string) ?? "";
						setSteers((p) => p.map((x) => (x.text === txt ? { ...x, delivered: true } : x)));
					} else if (event === "tool_start") {
						// keep the assistant node VISIBLE (its tool chips render live as
						// each tool starts: running → done) — hiding it made every tool
						// call invisible until the final answer began
						const id = ensureAssistant();
						closeThought();
						// content streamed before this tool call is the model's visible
						// narration — pull it OUT of the (future) final answer and record
						// it as a step so it shows in the order it was said
						if (narrationBuf.trim()) {
							const seg = narrationBuf;
							narrationBuf = "";
							steps = [...steps, { kind: "narration", text: seg }];
							patchNode(sid, id, (n) => ({
								...n,
								content: n.content.slice(0, Math.max(0, n.content.length - seg.length)),
							}));
						}
						steps = [
							...steps,
							{
								kind: "tool",
								tool: (d.tool as string) ?? "tool",
								args: d.args,
								done: false,
							},
						];
						const toolId = makeUuid();
						appendNode(sid, {
							id: toolId,
							parentId: assistantId ?? userNodeId,
							children: [],
							role: "tool",
							content: "",
							tool: (d.tool as string) ?? "tool",
							args: d.args,
							done: false,
							open: false,
							createdAt: Date.now(),
						});
						patchSteps(id);
					} else if (event === "tool_end") {
						steps = steps.map((s) =>
							s.kind === "tool" && s.tool === (d.tool as string) && !s.done
								? { ...s, done: true, result: d.result }
								: s,
						);
						setSessions((ss) =>
							ss.map((s) =>
								s.id !== sid
									? s
									: {
											...s,
											updatedAt: Date.now(),
											nodes: s.nodes.map((n) =>
												n.role === "tool" && n.tool === (d.tool as string) && !n.done
													? { ...n, done: true, result: d.result }
													: n,
											),
										},
							),
						);
						if (assistantId) patchSteps(assistantId);
					} else if (event === "cite_register") {
						const cite = d as unknown as Citation;
						if (assistantId && cite?.id != null) {
							patchNode(sid, assistantId, (n) => {
								const prev = n.citations ?? [];
								if (prev.some((c) => c.id === cite.id)) return n;
								return { ...n, citations: [...prev, cite] };
							});
						}
					} else if (event === "title") {
						// backend-generated first-exchange title (same model as the
						// turn) — replaces the naive first-42-chars placeholder.
						// The debounced save persists it; later renames and turns
						// never trigger a new one server-side.
						const t = String((d as Record<string, unknown>).title ?? "")
							.trim()
							.slice(0, 60);
						if (t) {
							setSessions((ss) =>
								ss.map((x) =>
									x.id === sid ? { ...x, title: t, updatedAt: Date.now() } : x,
								),
							);
						}
					} else if (event === "done") {
						receivedDone = true;
						closeThought();
						if (!assistantId) {
							// nothing streamed at all — surface the final answer directly
							const id = makeUuid();
							const doneCites = (d.citations as Citation[] | undefined) ?? [];
							appendNode(sid, {
								id,
								parentId: userNodeId,
								children: [],
								role: "assistant",
								content: (d.answer as string) ?? "",
								streaming: false,
								thinkingDone: true,
								thinking: turnThinking || undefined,
								steps,
								citations: doneCites.length ? doneCites : undefined,
								createdAt: Date.now(),
							});
							setActiveNode(sid, id);
						} else {
							const doneCites = (d.citations as Citation[] | undefined) ?? [];
							patchNode(sid, assistantId, (n) => ({
								...n,
								streaming: false,
								thinkingDone: true,
								intermediate: false,
								thinking: n.thinking || turnThinking || undefined,
								model: (d.model as string) || undefined,
								tokens: (d.usage as MsgNode["tokens"]) || undefined,
								steps,
								citations:
									doneCites.length > 0
										? doneCites
										: n.citations?.length
											? n.citations
											: undefined,
							}));
						}
					} else if (event === "error") {
						// backend runner failed (run_turn raised) — the stream closes
						// right after, so surface the exact message AS A VISIBLE NODE
						// (a status line alone is invisible — the user saw thinking +
						// tools then nothing)
						closeThought();
						const errText = `⚠ Stream failed: ${String(d?.message ?? "stream error")}`;
						if (assistantId) {
							patchNode(sid, assistantId, (n) => ({
								...n,
								streaming: false,
								intermediate: false,
								content: (n.content || "") + "\n\n" + errText,
								steps,
							}));
						} else {
							// Record the id: without this, .finally() below still sees
							// assistantId === null and appends a SECOND error node under
							// the same parent, so one failed turn rendered as two ⚠
							// bubbles with bogus v1/v2 branch chips.
							assistantId = makeUuid();
							appendNode(sid, {
								id: assistantId,
								parentId: userNodeId,
								children: [],
								role: "assistant",
								content: errText,
								streaming: false,
								thinkingDone: true,
								steps,
								createdAt: Date.now(),
							});
							setActiveNode(sid, assistantId);
						}
					}
				},
				history,
				model ?? undefined,
				userNodeId,
				attachments.map((a) => a.id),
				ac.signal,
				serverId ?? null,
				sid,
				// Looked up by THIS conversation's course, so a view published for
				// another course can never be attached to this turn.
				courseId == null ? null : (viewRef.current.get(courseId) ?? null),
				assistantNodeId ?? null,
				parentNodeId ?? null,
				budgetChars ?? null,
			)
				.catch(async (err) => {
					closeThought();
					if (ac.signal.aborted) {
						// user-initiated stop — keep whatever streamed, no scary warning
						if (assistantId) {
							patchNode(sid, assistantId, (n) => ({
								...n,
								streaming: false,
								thinkingDone: true,
								steps,
							}));
						}
						return;
					}
					// surface stream failures IN the chat — never silent
					const errMsg = String(err?.message ?? err) || "unknown stream error";
					// The server stores each turn itself now, under the id this
					// turn was given. If it finished the answer while this browser
					// was losing the stream, that answer exists — show it instead
					// of an error notice. This is the "⚠ Stream failed: Error in
					// input stream" case: the work was never lost, it was just
					// unread.
					if (assistantId && serverId) {
						try {
							const fresh = await api.chatSessionGet(serverId);
							const saved = (
								(fresh.nodes ?? []) as { id?: string; content?: string }[]
							).find((n) => n.id === assistantId);
							if (saved && typeof saved.content === "string" && saved.content) {
								const recovered = saved.content;
								patchNode(sid, assistantId, (n) => ({
									...n,
									// the server's copy is the finished one
									content: recovered,
									streaming: false,
									thinkingDone: true,
									steps: n.steps?.length ? n.steps : steps,
								}));
								// tell .finally() the turn completed, so it does not
								// stamp a "no done event" warning over the answer
								receivedDone = true;
								return;
							}
						} catch {
							/* reconciliation is best-effort — fall through */
						}
					}
					if (assistantId) {
						patchNode(sid, assistantId, (n) => ({
							...n,
							streaming: false,
							thinkingDone: true,
							content: n.content || `⚠ Stream failed: ${errMsg}`,
							steps,
						}));
					} else {
						// see the stream-error branch above: recording the id prevents
						// .finally() from appending a duplicate error node
						assistantId = makeUuid();
						appendNode(sid, {
							id: assistantId,
							parentId: userNodeId,
							children: [],
							role: "assistant",
							content: `⚠ Stream failed: ${errMsg}`,
							streaming: false,
							thinkingDone: true,
							steps,
							createdAt: Date.now(),
						});
						setActiveNode(sid, assistantId);
					}
				})
				.finally(() => {
					turnAbortRef.current = null;
					if (!receivedDone && !assistantId && !ac.signal.aborted) {
						const eid = makeUuid();
						appendNode(sid, {
							id: eid,
							parentId: userNodeId,
							children: [],
							role: "assistant",
							content:
								"⚠ The response ended before completing (no done event). Try again.",
							streaming: false,
							thinkingDone: true,
							steps,
							createdAt: Date.now(),
						});
						setActiveNode(sid, eid);
					} else if (!receivedDone && assistantId) {
						patchNode(sid, assistantId, (n) => ({
							...n,
							streaming: false,
							thinkingDone: true,
							content:
								n.content || "⚠ The response ended before completing. Try again.",
							steps,
						}));
					}
					busyRef.current = false;
					setBusy(false);
				});
		},
		[sessions, patchNode, setActiveNode],
	);

	/**
	 * Steer the turn that is already running. This is not a new question: the
	 * running turn reads it at its next step boundary, so the work done so far
	 * is kept and redirected rather than thrown away and restarted.
	 */
	const steer = useCallback(
		(text: string): boolean => {
			const t = text.trim();
			if (!t) return false;
			const serverId = liveTurnServerId.current;
			if (!serverId) return false;
			setSteers((p) => [...p, { text: t, delivered: false }]);
			void api.chatSteer(serverId, t).catch(() => {
				// the turn finished before it could be read
				setSteers((p) => p.filter((x) => x.text !== t || x.delivered));
			});
			return true;
		},
		[],
	);

	const send = useCallback(
		(
			courseId: number,
			text: string,
			attachments: ChatAttachment[] = [],
		): boolean => {
			if (busyRef.current || (!text.trim() && !attachments.length)) return false;
			let sid = activeFor(courseId)?.id;
			if (!sid) {
				// first message of a new session — create it inline (async newChat
				// would drop the message)
				const s = makeSession(courseId);
				sid = s.id;
				setSessions((ss) => [s, ...ss].slice(0, MAX_SESSIONS));
				setActiveMap((m) => ({ ...m, [courseId]: s.id }));
			}
			const session = sessions.find((x) => x.id === sid) ?? {
				id: sid!,
				courseId,
				title: "",
				createdAt: 0,
				updatedAt: 0,
				nodes: [],
				activeNodeId: null,
			};
			// Everything the model needs to remember about earlier turns: the tool
			// calls AND their results (see lib/chatHistory). The server swaps in the
			// exact bytes each turn sent and enforces the budget in one batched pass
			// (agent/history.py) — the budget below only says how much it may keep.
			const turnModel = resolveTurnModel(session, modelRef.current, modelsRef.current);
			const history: WireMessage[] = buildHistory(
				historyNodes(pathFor(session), session.nodes),
			);
			const budgetChars = budgetForModel(turnModel ? contexts[turnModel] : undefined);

			const userNodeId = makeUuid();
			// Both ids exist before the request goes out: the server stores this
			// turn under them, so the answer does not depend on this browser
			// surviving to save it.
			const assistantNodeId = makeUuid();
			const parentNodeId = session.activeNodeId ?? null;
			setSessions((ss) =>
				ss.map((s) => {
					if (s.id !== sid) return s;
					const userNode: MsgNode = {
						id: userNodeId,
						parentId: s.activeNodeId,
						children: [],
						role: "user",
						content: text,
						attachments: attachments.length ? attachments : undefined,
						createdAt: Date.now(),
					};
					const nodes = s.activeNodeId
						? s.nodes.map((n) =>
								n.id === s.activeNodeId
									? { ...n, children: [...n.children, userNodeId] }
									: n,
							)
						: s.nodes;
					return {
						...s,
						title: s.nodes.length === 0 ? text.slice(0, 42) : s.title,
						updatedAt: Date.now(),
						activeNodeId: userNodeId,
						nodes: [...nodes, userNode],
					};
				}),
			);
			busyRef.current = true;
			setBusy(true);
			try {
				setLastCourse(courseId);
			} catch {
				/* never let a non-critical write kill the stream */
			}
			// Resolve the model for this turn. The session stores its own model
			// (stamped on first send); fall back to the current selector value,
			// then to the first live model. If the chosen model was removed from
			// the provider, substitute the first available so we never 402.
			// Use modelRef to avoid stale closure (picker change must be seen immediately).
			const live = modelsRef.current;
			const effective = resolveTurnModel(session, modelRef.current, live);
			// Stamp the session's model now (write-through on message) so
			// reopening restores it — even if the user only picked it in the UI.
			if (effective && session.model !== effective) {
				setSessions((ss) =>
					ss.map((x) =>
						x.id === sid ? { ...x, model: effective, updatedAt: Date.now() } : x,
					),
				);
			}
			streamTurn(
				sid,
				userNodeId,
				text,
				courseId,
				history,
				attachments,
				effective,
				activeFor(courseId)?.serverId,
				parentNodeId,
				assistantNodeId,
				budgetChars,
			);
			return true;
		},
		[activeFor, sessions, setLastCourse, streamTurn, contexts],
	);

	const regenerate = useCallback(
		(sessionId: string, nodeId: string) => {
			if (busyRef.current) return;
			const session = sessions.find((s) => s.id === sessionId);
			if (!session) return;
			const target = session.nodes.find((n) => n.id === nodeId);
			if (!target || target.role !== "assistant") return;
			const parentId = target.parentId;
			const userNode = session.nodes.find((n) => n.id === parentId);
			if (!userNode) return;
			// History is everything BEFORE the user message being re-sent. The
			// previous version filtered only parentId out of the full active path,
			// so the answer being regenerated — and every turn after it — was still
			// sent to the model. That biased the new answer toward the old one,
			// inflated tokens, and leaked other branches' context.
			const path = pathFor(session);
			const cutAt = path.findIndex((n) => n.id === parentId);
			const history: WireMessage[] = buildHistory(
				historyNodes(cutAt >= 0 ? path.slice(0, cutAt) : path, session.nodes),
			);
			const budgetChars = budgetForModel(
				contexts[resolveTurnModel(session, modelRef.current, modelsRef.current) ?? ""],
			);
			busyRef.current = true;
			setBusy(true);
			streamTurn(
				sessionId,
				userNode.id,
				userNode.content,
				session.courseId,
				history,
				userNode.attachments ?? [],
				resolveTurnModel(session, modelRef.current, modelsRef.current),
				session.serverId,
				// A regeneration is a whole new turn: the server stores it under
				// these ids exactly like a first send, so a lost stream cannot
				// dissolve the answer.
				userNode.parentId ?? null,
				makeUuid(),
				budgetChars,
			);
		},
		[sessions, streamTurn, contexts],
	);

	const editMessage = useCallback(
		(sessionId: string, nodeId: string, newText: string) => {
			if (busyRef.current || !newText.trim()) return;
			const session = sessions.find((s) => s.id === sessionId);
			if (!session) return;
			const target = session.nodes.find((n) => n.id === nodeId);
			if (!target || target.role !== "user") return;
			const doomed = collectSubtree(session.nodes, nodeId);
			// the user message itself survives (rewritten) — only its DESCENDANTS
			// are deleted. Removing the node too left the re-sent turn streaming
			// into a ghost parent: the user message vanished and only the new
			// assistant response rendered.
			doomed.delete(nodeId);
			// The old answer and everything under it are gone: say so explicitly,
			// otherwise the server keeps them and the next load brings them back
			// beside the new answer (a fork the user never asked for).
			recordDeletions(session.serverId, doomed);
			// Edit-and-resend needs the SAME history as a normal send: dropping the
			// tool trace here meant editing a typo in message 3 of a long
			// conversation silently rewound the model to prose-only.
			const editableModel = resolveTurnModel(session, modelRef.current, modelsRef.current);
			const history: WireMessage[] = buildHistory(
				historyNodes(
					pathFor(session).filter((n) => n.id !== nodeId && !doomed.has(n.id)),
					session.nodes,
				),
			);
			const budgetChars = budgetForModel(editableModel ? contexts[editableModel] : undefined);
			setSessions((ss) =>
				ss.map((s) => {
					if (s.id !== sessionId) return s;
					return {
						...s,
						updatedAt: Date.now(),
						activeNodeId: nodeId,
						nodes: s.nodes
							.filter((n) => !doomed.has(n.id))
							.map((n) =>
								n.children.some((c) => doomed.has(c))
									? { ...n, children: n.children.filter((c) => !doomed.has(c)) }
									: n,
							)
							.map((n) => (n.id === nodeId ? { ...n, content: newText } : n)),
					};
				}),
			);
			busyRef.current = true;
			setBusy(true);
			streamTurn(
				sessionId,
				nodeId,
				newText,
				session.courseId,
				history,
				target.attachments ?? [],
				resolveTurnModel(session, modelRef.current, modelsRef.current),
				session.serverId,
				// Edit-and-resend: same persistence as a normal send. The edited
				// message keeps its id (the server upserts it) and the new reply
				// gets a fresh one, so the replacement turn is stored too.
				target.parentId ?? null,
				makeUuid(),
				budgetChars,
			);
		},
		[sessions, streamTurn, recordDeletions, contexts],
	);

	const deleteMessage = useCallback(
		(sessionId: string, nodeId: string) => {
			const session = sessions.find((s) => s.id === sessionId);
			if (!session) return;
			const target = session.nodes.find((n) => n.id === nodeId);
			if (!target) return;
			const parentId = target.parentId;
			// Delete JUST this message and REJOIN the conversation: direct
			// user/assistant children re-parent to the deleted node's parent, so
			// deleting a middle user message no longer wipes every later message
			// (the old behavior forced deleting the assistant reply first).
			// Tool/intermediate nodes are artifacts and die with their parent.
			const kids = session.nodes.filter((n) => n.parentId === nodeId);
			const rejoin = kids.filter(
				(k) => k.role !== "tool" && !(k.role === "assistant" && k.intermediate),
			);
			const artifactIds = new Set(
				kids.filter((k) => !rejoin.some((r) => r.id === k.id)).map((k) => k.id),
			);
			recordDeletions(session.serverId, [nodeId, ...artifactIds]);
			const nodes = session.nodes
				.filter((n) => n.id !== nodeId && !artifactIds.has(n.id))
				.map((n) => {
					if (n.id === parentId) {
						const keep = n.children.filter(
							(c) => c !== nodeId && !artifactIds.has(c),
						);
						return { ...n, children: [...keep, ...rejoin.map((k) => k.id)] };
					}
					return rejoin.some((k) => k.id === n.id) ? { ...n, parentId } : n;
				});
			// active node: if we deleted the active message, fall back to a
			// remaining sibling branch first (deleting a regenerated v2 shows v1),
			// then to the parent
			let activeNodeId = session.activeNodeId;
			if (activeNodeId === nodeId) {
				const parent = nodes.find((n) => n.id === parentId);
				const siblings = (parent?.children ?? [])
					.map((id) => nodes.find((n) => n.id === id))
					.filter((n): n is MsgNode => !!n && n.role !== "tool");
				// Show the surviving version of that turn, down to its own end —
				// pointing at the fork child would hide the rest of its branch.
				const last = siblings.at(-1);
				activeNodeId = last ? tipOf(nodes, last.id) : parentId;
			}
			// safety: never leave the path rooted at a missing node
			if (activeNodeId && !nodes.some((n) => n.id === activeNodeId)) {
				const lastRoot = rootBranches(nodes).at(-1);
				activeNodeId = lastRoot ? tipOf(nodes, lastRoot.id) : null;
			}
			if (nodes.length === 0) {
				// the last message is gone → the session is empty → drop it entirely
				if (session.serverId != null) {
					deletedRef.current.delete(session.serverId);
					api
						.chatSessionDelete(session.serverId)
						.catch((e) => console.error("[chat-sync] delete failed:", e));
				}
				setSessions((ss) => ss.filter((s) => s.id !== sessionId));
				return;
			}
			setSessions((ss) =>
				ss.map((s) =>
					s.id === sessionId
						? { ...s, updatedAt: Date.now(), activeNodeId, nodes }
						: s,
				),
			);
		},
		[sessions, recordDeletions],
	);

	const setActiveBranch = useCallback(
		(sessionId: string, nodeId: string) => {
			// A chip names the FIRST node of another branch; the transcript is the
			// ancestor chain of the active node, so activating that first node
			// dropped every later turn on the branch from the screen. Land on the
			// tip instead, preferring where the reader already was.
			const s = sessionsRef.current.find((x) => x.id === sessionId);
			setActiveNode(
				sessionId,
				s ? tipOf(s.nodes, nodeId, s.activeNodeId) : nodeId,
			);
		},
		[setActiveNode],
	);

	// Abort the in-flight turn. Whatever streamed stays on screen; the
	// stream closes and busy clears via streamTurn's finally.
	const stop = useCallback(() => {
		turnAbortRef.current?.abort();
	}, []);

	const value = useMemo<ChatContextValue>(
		() => ({
			sessions,
			busy,
			lastCourseId,
			model,
			setModel,
			models,
			contexts,
			pinned,
			setPinned,
			setLastCourse,
			publishView,
			sessionsFor,
			activeFor,
			sessionsLoading: loadingIds,
			sessionsFailed: failedIds,
			ensureSessionLoaded: ensureLoaded,
			reloadSession,
			serverReady,
			openSession,
			setSessionModel,
			newChat,
			renameSession,
			deleteSession,
			send,
			steer,
			steers,
			stop,
			regenerate,
			editMessage,
			deleteMessage,
			setActiveBranch,
		}),
		[
			sessions,
			busy,
			lastCourseId,
			model,
			setModel,
			models,
			contexts,
			pinned,
			setPinned,
			setLastCourse,
			publishView,
			sessionsFor,
			activeFor,
			loadingIds,
			failedIds,
			ensureLoaded,
			reloadSession,
			serverReady,
			openSession,
			setSessionModel,
			newChat,
			renameSession,
			deleteSession,
			send,
			steer,
			steers,
			regenerate,
			editMessage,
			deleteMessage,
			setActiveBranch,
		],
	);

	return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextValue {
	const ctx = useContext(ChatContext);
	if (!ctx) throw new Error("useChat must be used within ChatProvider");
	return ctx;
}
