import {
	memo,
	useCallback,
	useEffect,
	useMemo,
	useRef,
	useState,
	type KeyboardEvent,
	type ReactNode,
} from "react";
import { useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import {
	ArrowUp,
	Brain,
	Check,
	ChevronDown,
	Cpu,
	History,
	Loader2,
	Pin,
	Plus,
	RefreshCw,
	Square,
	SquarePen,
	Trash2,
	Wrench,
} from "lucide-react";
import { CampusLogo } from "@/components/CampusLogo";
import { courseColor } from "@/lib/courses";
import { fmtRelative } from "@/lib/format";
import { api, type ChatAttachment } from "@/api/client";
import { getLlmModel } from "@/lib/appConfig";
import { listKeys, useListCursor, useZoneKeys } from "@/lib/keynav";
import { ZenMarkdown } from "@/lib/ZenMarkdown";
import type { CitationMeta } from "@/lib/md";
import { fileRefAction } from "@/lib/fileRefAction";
import { WORKSPACE_OPEN_EVENT, type ResolvedRef } from "@/lib/refs";
import { activityAt, useChat, pathFor, type Citation, type MsgNode, type StepItem } from "./ChatContext";
import { rootBranches } from "@/lib/chatTree";
import type { Course } from "@/types";

const SUGGESTIONS = [
	"What's due this week?",
	"Summarize recent announcements",
	"Explain a concept from the course content",
	"What should I study next?",
];

/** Render tool args/results (objects arrive from the API) as readable JSON. */
function formatDetail(v: unknown): string {
	if (v == null) return "";
	if (typeof v === "string") return v;
	try {
		return JSON.stringify(v, null, 2);
	} catch {
		return String(v);
	}
}

/** Chat markdown is the same unified ZenMarkdown renderer as the content
 *  pages. Renders are rAF-throttled so token-by-token streaming stays
 *  smooth (content updates coalesce to one re-render per frame instead of
 *  one per token). memo() keeps finished messages from re-rendering when
 *  the composer re-renders the chat (typing previously wiped every
 *  message's innerHTML — code headers and images flickered). */
const ChatMd = memo(function ChatMd({
	content,
	citations,
	frozen,
	assetBase,
}: {
	content: string;
	citations?: CitationMeta[];
	/** False while the turn is still running — see ZenMarkdown. */
	frozen?: boolean;
	/** Resolves relative image srcs to the course's asset route. */
	assetBase?: string;
}) {
	const [rendered, setRendered] = useState(content);
	const citeMap = useMemo(() => {
		if (!citations?.length) return undefined;
		const m: Record<number, CitationMeta> = {};
		for (const c of citations) m[c.id] = c;
		return m;
	}, [citations]);
	useEffect(() => {
		const raf = requestAnimationFrame(() => setRendered(content));
		return () => cancelAnimationFrame(raf);
	}, [content]);
	return <ZenMarkdown content={rendered} citations={citeMap} frozen={frozen} assetBase={assetBase} />;
});

function shortModel(id: string): string {
	const i = id.lastIndexOf("/");
	return i >= 0 ? id.slice(i + 1) : id;
}

function fmtTokens(n?: number): string {
	if (!n) return "";
	return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

function greeting(): string {
	const h = new Date().getHours();
	if (h < 5) return "Up late";
	if (h < 12) return "Good morning";
	if (h < 17) return "Good afternoon";
	return "Good evening";
}

interface Props {
	courseId: number;
	course?: Course;
	/** Show a course-switcher pill in the header (mobile chat tab). */
	courses?: Course[];
	onPickCourse?: (courseId: number) => void;
}

export function ChatView({ courseId, course, courses, onPickCourse }: Props) {
	const navigate = useNavigate();
	// Relative images in an answer (`![](a2-q1.1.png)` — what the agent writes
	// after rendering a plot) resolve against the course workspace, not the SPA
	// route. Same prefix the server's _asset_url builds for Downloads.
	const assetBase = course?.term && course?.code
		? `/api/assets/${encodeURIComponent(course.term)}/${encodeURIComponent(course.code.replace(/\s+/g, ""))}`
		: undefined;
	const {
		busy,
		steer,
		steers,
		sessionsFor,
		activeFor,
		sessionsFailed,
		ensureSessionLoaded,
		reloadSession,
		serverReady,
		openSession,
		newChat,
		renameSession,
		deleteSession,
		send,
		stop,
		regenerate,
		editMessage,
		deleteMessage,
		setActiveBranch,
		model,
		setModel,
		models,
		contexts,
		pinned,
		setPinned,
		setSessionModel,
	} = useChat();
	const [input, setInput] = useState("");
	const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
	const [uploading, setUploading] = useState(false);
	const [uploadError, setUploadError] = useState<string | null>(null);
	const [historyOpen, setHistoryOpen] = useState(false);
	const [pickerOpen, setPickerOpen] = useState(false);
	const [modelOpen, setModelOpen] = useState(false);
	const [modelQuery, setModelQuery] = useState("");
	const [renamingTitle, setRenamingTitle] = useState(false);
	const [renameTitleText, setRenameTitleText] = useState("");
	const filteredModels = useMemo(
		() => {
			const q = modelQuery.trim().toLowerCase();
			const filtered = q
				? models.filter((m) => m.toLowerCase().includes(q))
				: models.slice();
			// Pinned models float to the top (stable order); the rest follow.
			const pinnedSet = new Set(pinned);
			return filtered.sort((a, b) => {
				const pa = pinnedSet.has(a) ? 0 : 1;
				const pb = pinnedSet.has(b) ? 0 : 1;
				if (pa !== pb) return pa - pb;
				return a.localeCompare(b);
			});
		},
		[models, modelQuery, pinned],
	);
	// server-configured default model (config llm_model) — used for the
	// context-window fallback when nothing is explicitly selected
	const ctxDefault = getLlmModel() || filteredModels[0] || "";
	const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>(
		{},
	);
	const [expandedStepDetail, setExpandedStepDetail] = useState<
		Record<string, boolean>
	>({});
	const [editingNodeId, setEditingNodeId] = useState<string | null>(null);
	const [editText, setEditText] = useState("");
	const scrollRef = useRef<HTMLDivElement>(null);
	const inputRef = useRef<HTMLTextAreaElement>(null);
	const fileInputRef = useRef<HTMLInputElement>(null);
	const historyRef = useRef<HTMLDivElement>(null);
	const pickerRef = useRef<HTMLDivElement>(null);
	const modelRef = useRef<HTMLDivElement>(null);

	const session = activeFor(courseId);
	// Most recent first. sessionsFor filters in state order, which after a server
	// merge is the order the sessions arrived in — so the history read as though it
	// had been shuffled. Both the sidebar and this popover sort their own copy,
	// which is why one looked right and the other did not.
	const courseSessions = useMemo(
		() => [...sessionsFor(courseId)].sort((a, b) => b.updatedAt - a.updatedAt),
		[sessionsFor, courseId],
	);
	// Effective model that will actually be used for the next turn (session
	// stamp wins over global picker, matching ChatContext.resolveTurnModel)
	const effectiveModel = useMemo(() => {
		let e: string | null = session?.model || model || (models[0] ?? null);
		if (e && models.length && !models.includes(e)) e = models[0] ?? null;
		return e;
	}, [session?.model, model, models]);
	const path = session ? pathFor(session) : [];
	// Which nodes are on the branch being shown. A chip belongs to the active
	// branch when its target sits somewhere on this path, not only when it is
	// the tip — the tip is several turns below any fork, so comparing against
	// activeNodeId alone meant no chip was ever highlighted while the
	// conversation was playing correctly.
	const activeIds = new Set(path.map((n) => n.id));
	const lastAssistant = [...path]
		.reverse()
		.find((n) => n.role === "assistant" && !n.intermediate);
	// real context window of the effective model (what will actually be used)
	const ctxMax = effectiveModel
		? (contexts[effectiveModel] ?? null)
		: ctxDefault
			? (contexts[ctxDefault] ?? null)
			: null;
	const ctxText =
		lastAssistant?.tokens?.prompt_tokens != null
			? `${fmtTokens(lastAssistant.tokens.prompt_tokens)}${ctxMax ? `/${fmtTokens(ctxMax)}` : ""}`
			: "";

	// keyboard cursor inside the history popover (0 = New chat, 1.. = sessions)
	const histCount = courseSessions.length + 1;
	const histList = useListCursor(histCount);
	// keyboard cursor inside the model picker (0.. = models)
	const modelCount = filteredModels.length;
	const modelList = useListCursor(modelCount);

	useEffect(() => {
		if (!modelOpen) return;
		const idx = effectiveModel ? filteredModels.indexOf(effectiveModel) : -1;
		modelList.setCursor(idx >= 0 ? idx : filteredModels.length > 0 ? 0 : -1);
	}, [modelOpen, filteredModels, effectiveModel]);

	// opening the history popover always starts on "New chat"
	useEffect(() => {
		if (historyOpen) histList.setCursor(0);
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [historyOpen]);

	const pickModelAt = (i: number) => {
		const m = filteredModels[i];
		if (!m) return;
		// Update global picker and, if a chat is active, stamp its session too
		// so "selected B but used A" can never happen (session precedence is
		// visible and override is immediate).
		if (session) setSessionModel(session.id, m);
		else setModel(m);
		setModelOpen(false);
	};

	const onModelSearchKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
		if (e.key === "ArrowDown") {
			e.preventDefault();
			modelList.move(1);
			return;
		}
		if (e.key === "ArrowUp") {
			e.preventDefault();
			modelList.move(-1);
			return;
		}
		if (e.key === "Enter") {
			e.preventDefault();
			if (modelList.cursor >= 0) pickModelAt(modelList.cursor);
			else if (filteredModels[0]) pickModelAt(0);
			return;
		}
		if (e.key === "Escape") {
			e.preventDefault();
			setModelOpen(false);
		}
	};

	// Chat zone keys: j/k scroll, g/G jump, Enter/i focus the input, n new
	// chat, r regenerate, h history, m model picker (j/k + Enter navigate
	// each popover, Esc closes).
	useZoneKeys("chat", (key) => {
		if (historyOpen) {
			const pick = (i: number) => {
				if (i === 0) {
					newChat(courseId);
					setHistoryOpen(false);
				} else {
					const s = courseSessions[i - 1];
					if (s) {
						openSession(courseId, s.id);
						setHistoryOpen(false);
					}
				}
			};
			if (key === "Escape") {
				setHistoryOpen(false);
				return true;
			}
			// 'h' closes the history it opened
			if (key === "h") {
				setHistoryOpen(false);
				return true;
			}
			return listKeys(key, histList, () => pick(histList.cursor));
		}
		if (modelOpen) {
			if (key === "Escape") {
				setModelOpen(false);
				return true;
			}
			// 'm' closes the picker it opened
			if (key === "m") {
				setModelOpen(false);
				return true;
			}
			return listKeys(key, modelList, () => pickModelAt(modelList.cursor));
		}
		switch (key) {
			case "j":
			case "ArrowDown":
				scrollRef.current?.scrollBy({ top: 120 });
				return true;
			case "k":
			case "ArrowUp":
				scrollRef.current?.scrollBy({ top: -120 });
				return true;
			case "g":
			case "Home":
				if (scrollRef.current) scrollRef.current.scrollTop = 0;
				return true;
			case "G":
			case "End":
				if (scrollRef.current)
					scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
				return true;
			case "Enter":
			case "i":
				inputRef.current?.focus();
				return true;
			case "n":
				newChat(courseId);
				return true;
			case "r": {
				const la = lastAssistant;
				if (la && session && !busy && la.thinkingDone && !la.streaming) {
					regenerate(session.id, la.id);
					return true;
				}
				// can't regenerate right now — don't swallow, let it fall through
				return false;
			}
			case "h":
				setHistoryOpen((o) => !o);
				return true;
			case "m":
				setModelOpen(true);
				setModelQuery("");
				return true;
			case "Escape":
				setHistoryOpen(false);
				setPickerOpen(false);
				setModelOpen(false);
				return true;
			default:
				return false;
		}
	});

	// Sticky scroll: follow streaming output ONLY while the user is pinned
	// to the bottom — scrolling up detaches the follow until they return.
	const pinnedRef = useRef(true);

	useEffect(() => {
		const el = scrollRef.current;
		if (!el) return;
		const onScroll = () => {
			pinnedRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
		};
		el.addEventListener("scroll", onScroll, { passive: true });
		return () => el.removeEventListener("scroll", onScroll);
	}, []);

	useEffect(() => {
		// switching sessions always jumps to the newest message and re-pins
		pinnedRef.current = true;
		const el = scrollRef.current;
		if (el) el.scrollTop = el.scrollHeight;
	}, [session?.id]);

	useEffect(() => {
		const el = scrollRef.current;
		if (!el || !pinnedRef.current) return;
		el.scrollTop = el.scrollHeight;
	}, [session?.nodes, session?.activeNodeId]);

	// The two effects above run on MOUNT, but the content keeps growing after
	// that: mermaid diagrams render asynchronously, code headers are injected,
	// images finish loading. Each of those adds height below the viewport, so a
	// scroll that WAS at the bottom ends up parked mid-history — which is why a
	// reload showed "some other part of the chat" instead of the newest message
	// (it looked like a different chat; it was the same one, mis-anchored).
	// Re-anchor on every content resize while the user is still pinned, and only
	// while pinned, so scrolling up to read is never yanked away.
	useEffect(() => {
		const el = scrollRef.current;
		if (!el) return;
		const anchor = () => {
			if (pinnedRef.current) el.scrollTop = el.scrollHeight;
		};
		const ro = new ResizeObserver(anchor);
		ro.observe(el);
		// Observe the scrollable CONTENT too: growth of the inner block is what
		// actually moves the bottom (the viewport itself may not resize at all).
		const content = el.firstElementChild;
		if (content) ro.observe(content);
		return () => ro.disconnect();
	}, []);

	// Pull past the BOTTOM of the conversation to re-read it from the server.
	//
	// On a phone the browser either bounces the whole page or shows an
	// overscroll glow there; `overscroll-behavior: contain` on .chat-scroll keeps
	// the gesture inside the chat, and this turns it into the repair the user
	// actually wants when this device's copy has drifted from the server. It
	// calls reloadSession, which skips the freshness verdict entirely.
	//
	// Deliberately imperative: touchmove fires ~60 times a second, and
	// re-rendering a whole conversation on every one of those is not affordable
	// on a phone. The drag only moves a height and an opacity; React hears about
	// the two states that change text (`armed`, `refreshing`).
	const PULL_TRIGGER = 64;
	const pullBarRef = useRef<HTMLDivElement>(null);
	const [pullArmed, setPullArmed] = useState(false);
	const [refreshing, setRefreshing] = useState(false);
	const refreshingRef = useRef(false);
	const sessionIdForPull = useRef<string | null>(null);
	useEffect(() => {
		sessionIdForPull.current = session?.id ?? null;
	}, [session?.id]);

	const startRefresh = useCallback(() => {
		const id = sessionIdForPull.current;
		if (!id || refreshingRef.current) return;
		refreshingRef.current = true;
		setRefreshing(true);
		// The reader asked for the newest state, so follow it to the bottom again
		// even if they had scrolled up.
		pinnedRef.current = true;
		void reloadSession(id).finally(() => {
			refreshingRef.current = false;
			setRefreshing(false);
			// Collapse the indicator only now, so "Refreshing from server" stays
			// visible while the fetch is actually running.
			const bar = pullBarRef.current;
			if (bar) bar.style.height = "0px";
			requestAnimationFrame(() => {
				const el = scrollRef.current;
				if (el) el.scrollTop = el.scrollHeight;
			});
		});
	}, [reloadSession]);

	useEffect(() => {
		const el = scrollRef.current;
		if (!el) return;
		// Coarse pointer only: a desktop wheel has no bottom overscroll to give,
		// and its user can press r/refresh.
		if (!window.matchMedia("(pointer: coarse)").matches) return;
		const bar = pullBarRef.current;
		let armed = false;      // is this gesture a pull (it started at the bottom)?
		let startY = 0;
		let value = 0;
		const render = (next: number) => {
			value = next;
			if (bar) bar.style.height = `${next.toFixed(1)}px`;
			const isArmed = next >= PULL_TRIGGER;
			// Only when the threshold flips, so a drag cannot trigger renders.
			setPullArmed((prev) => (prev === isArmed ? prev : isArmed));
		};
		const onStart = (ev: TouchEvent) => {
			if (refreshingRef.current || ev.touches.length !== 1) {
				armed = false;
				return;
			}
			// Only from the bottom: pulling mid-history is a mis-swipe.
			armed = el.scrollHeight - el.scrollTop - el.clientHeight < 4;
			startY = ev.touches[0].clientY;
		};
		const onMove = (ev: TouchEvent) => {
			if (!armed) return;
			const dy = startY - ev.touches[0].clientY; // finger moving up is positive
			if (dy <= 0) {
				render(0);
				return;
			}
			// Rubber band: half the distance, capped, so the drag resists.
			render(Math.min(dy * 0.5, 96));
			if (ev.cancelable) ev.preventDefault();
		};
		const finish = () => {
			if (!armed) {
				render(0);
				return;
			}
			armed = false;
			const shouldRefresh = value >= PULL_TRIGGER;
			// Leave it open at a readable height while the fetch runs; startRefresh
			// collapses it when the tree is back.
			render(shouldRefresh ? 28 : 0);
			if (shouldRefresh) startRefresh();
		};
		el.addEventListener("touchstart", onStart, { passive: true });
		el.addEventListener("touchmove", onMove, { passive: false });
		el.addEventListener("touchend", finish);
		el.addEventListener("touchcancel", finish);
		return () => {
			el.removeEventListener("touchstart", onStart);
			el.removeEventListener("touchmove", onMove);
			el.removeEventListener("touchend", finish);
			el.removeEventListener("touchcancel", finish);
		};
	}, [startRefresh]);

	/** Tool children of an assistant node (fallback + tree semantics). Indexed
	 *  once per render (O(nodes)) rather than filtering session.nodes per node,
	 *  which was O(nodes²) while the message list was built. */
	const toolChildrenByParent = useMemo(() => {
		const m = new Map<string, MsgNode[]>();
		for (const n of session?.nodes ?? []) {
			if (n.role !== "tool" || !n.parentId) continue;
			const arr = m.get(n.parentId);
			if (arr) arr.push(n);
			else m.set(n.parentId, [n]);
		}
		return m;
	}, [session?.nodes]);
	const toolChildren = (assistantId: string): MsgNode[] =>
		toolChildrenByParent.get(assistantId) ?? [];

	/** Non-tool children of each node (branch forks). Indexed once per render
	 *  (O(nodes)) rather than filtering session.nodes for every rendered node. */
	const childrenByParent = useMemo(() => {
		const m = new Map<string, MsgNode[]>();
		for (const n of session?.nodes ?? []) {
			if (n.role === "tool" || n.intermediate || !n.parentId) continue;
			const arr = m.get(n.parentId);
			if (arr) arr.push(n);
			else m.set(n.parentId, [n]);
		}
		return m;
	}, [session?.nodes]);

	/** Session-wide citation pool, newest turn first: citation IDs restart at 1
	 *  every turn, but the model reuses [cite:N] across turns (and cites digest
	 *  findings that have no IDs at all). Per-node lookup merges own citations
	 *  first so a turn's own id=1 always beats an older turn's id=1.
	 *
	 *  Keyed on a SIGNATURE of the citation ids, not on session.nodes: the node
	 *  array gets a new identity on every streamed token, so rebuilding here
	 *  would mint a fresh array per message, defeat the memo()'d ChatMd, and make
	 *  ZenMarkdown re-parse the whole conversation's markdown on every token.*/
	const citationSig = useMemo(() => {
		let sig = "";
		for (const n of session?.nodes ?? []) {
			if (n.role !== "assistant" || !n.citations?.length) continue;
			// Every field the chip renders or the click resolves must be part of
			// the signature: a later `done` event can enrich a citation (e.g. add
			// a page) with the same id, and a stale map would swallow that.
			sig += `${n.id}:${JSON.stringify(
				n.citations.map((c) => [
					c.id,
					c.ref,
					c.label,
					c.excerpt ?? "",
					c.page ?? null,
					c.line ?? null,
					c.courseId ?? null,
					c.fileId ?? null,
					c.nodeId ?? null,
					c.kind ?? "",
				]),
			)}|`;
		}
		return sig;
	}, [session?.nodes]);
	const mergedCitesByNode = useMemo(() => {
		const nodes = session?.nodes ?? [];
		const pool: Citation[] = [];
		const seen = new Set<number>();
		for (let i = nodes.length - 1; i >= 0; i--) {
			const n = nodes[i];
			if (n.role !== "assistant" || !n.citations?.length) continue;
			for (const c of n.citations)
				if (!seen.has(c.id)) {
					seen.add(c.id);
					pool.push(c);
				}
		}
		const byNode = new Map<string, Citation[]>();
		for (const n of nodes) {
			if (n.role !== "assistant") continue;
			const own = n.citations ?? [];
			const ownIds = new Set(own.map((c) => c.id));
			// Only the pool citations this message actually references. Handing
			// every node the whole session pool meant one `cite_register` from ANY
			// turn changed every node's citation array, re-rendering and re-parsing
			// the entire conversation.
			const referenced = new Set<number>();
			for (const m of String(n.content ?? "").matchAll(/\[cite:(\d+)\]/g))
				referenced.add(Number(m[1]));
			const merged = [
				...own,
				...pool.filter((c) => !ownIds.has(c.id) && referenced.has(c.id)),
			];
			if (merged.length) byNode.set(n.id, merged);
		}
		return byNode;
		// `citationSig` captures every citation id/label; session.nodes is read
		// through the current render's closure, deliberately not a dependency.
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [citationSig]);

	/** Navigate to a resolved content target. Shared by both chip kinds: a
	 *  citation always lands here, and a file reference lands here when its
	 *  path turns out to be course material. */
	const gotoContent = useCallback(
		(cid: number, nodeId?: number, fileId?: number, page?: number) => {
			// If the PDF is already open, jump immediately (even when route unchanged).
			window.dispatchEvent(
				new CustomEvent("campus:goto-citation", {
					detail: { courseId: cid, nodeId, fileId, page },
				}),
			);

		// When the same document is already on screen, the event above is the
		// whole action: it posts the requested page to the already-loaded viewer.
		// Calling navigate() as well re-runs the route's effects and re-opens
		// the PDF from scratch, which is the reload the user sees.
		// Only skip navigation for the genuinely-same document, otherwise a
		// citation to a different file would silently do nothing.
		const currentFile = Number(new URLSearchParams(window.location.search).get("file"));
		const sameDoc =
			cid === courseId && fileId != null && fileId === currentFile;
		if (sameDoc) return;

			if (nodeId != null) {
				const q = new URLSearchParams();
				if (fileId != null) q.set("file", String(fileId));
				if (page != null) q.set("page", String(page));
				const qs = q.toString();
				navigate(
					`/courses/${cid}/content/${nodeId}${qs ? `?${qs}` : ""}`,
				);
				return;
			}

			if (fileId != null) {
				const q = new URLSearchParams({ file: String(fileId) });
				if (page != null) q.set("page", String(page));
				navigate(`/courses/${cid}/content?${q.toString()}`);
			}
		},
		[navigate],
	);

	const openCitation = useCallback(
		async (citeId: number, cites?: Citation[]) => {
			const c = cites?.find((x) => x.id === citeId);
			if (!c) return;
			const cid = c.courseId ?? courseId;
			if (!cid) return;

			let nodeId = c.nodeId ?? undefined;
			let fileId = c.fileId ?? undefined;

			if (!nodeId || !fileId) {
				try {
					const resolved = await api.resolveRef(cid, c.ref);
					nodeId = resolved.nodeId ?? nodeId;
					fileId = resolved.fileId ?? fileId;
				} catch {
					// fall through with what we have
				}
			}

			const page = c.page != null && c.page > 0 ? c.page : undefined;
			gotoContent(cid, nodeId, fileId, page);
		},
		[courseId, gotoContent],
	);

	/** Open a [[file:path]] reference. A path that resolves in the corpus is
	 *  served by the richer Content viewer; anything else is a workspace file,
	 *  so it opens in the Workspace tab with the file selected. */
	const openFileRef = useCallback(
		async (path: string) => {
			const cid = courseId;
			if (!cid) return;
			let resolved: ResolvedRef | null = null;
			try {
				resolved = await api.resolveRef(cid, path);
			} catch {
				// 404 for a workspace path — expected, not an error.
				resolved = null;
			}
			// Where it opens lives in fileRefAction() so the routing decision can be
			// tested; only the DOM half of this cannot be.
			const action = fileRefAction(resolved, cid);
			if (!action) return;
			if (action.kind === "content") {
				gotoContent(cid, action.nodeId, action.fileId);
				return;
			}
			navigate(action.href);
			// Tell the workspace directly. The URL alone cannot: react-router does
			// not re-render on a redundant navigation, so clicking this same chip
			// twice while that file's URL is already open would do nothing.
			window.dispatchEvent(
				new CustomEvent(WORKSPACE_OPEN_EVENT, { detail: { path: action.path } }),
			);
		},
		[courseId, gotoContent, navigate],
	);

	const onCitationClick = useCallback(
		(e: { target: EventTarget | null; preventDefault: () => void }, cites?: Citation[]) => {
			const el = e.target as HTMLElement;

			const citeBtn = el.closest<HTMLElement>("[data-cite-id]");
			if (citeBtn) {
				e.preventDefault();
				const id = Number(citeBtn.dataset.citeId);
				if (Number.isFinite(id)) void openCitation(id, cites);
				return;
			}

			const fileBtn = el.closest<HTMLElement>("[data-file-path]");
			if (fileBtn) {
				e.preventDefault();
				const path = fileBtn.dataset.filePath;
				if (path) void openFileRef(path);
			}
		},
		[openCitation, openFileRef],
	);

	/** A short humanized purpose for a tool call, from its most meaningful
	 *  argument (the "to do thing" in "Using some_tool to do thing"). */
	const toolPurpose = (tool: string, args?: unknown): string => {
		const a = (args ?? {}) as Record<string, unknown>;
		const pick = (...keys: string[]): string => {
			for (const k of keys) {
				const v = a[k];
				if (typeof v === "string" && v.trim()) return v.trim();
				if (typeof v === "number") return String(v);
			}
			return "";
		};
		const trunc = (s: string) => (s.length > 72 ? `${s.slice(0, 69)}…` : s);
		switch (tool) {
			case "content_read_file":
				return trunc(pick("path"));
			case "content_grep":
			case "web_search":
				return `search '${trunc(pick("query"))}'`;
			case "web_read":
				return trunc(pick("url"));
			case "course_map":
			case "content_list_files":
			case "harness_list_assignments":
			case "harness_get_announcements":
			case "harness_get_facts":
				return pick("course");
			case "terminal_run":
				return trunc(pick("command"));
			case "file_write":
				return trunc(pick("path"));
			case "mutate_add_fact":
				return trunc(pick("fact"));
			case "mutate_add_event":
				return trunc(pick("title"));
			case "mutate_update_assignment": {
				const id = pick("id");
				const due = pick("due_at");
				if (due) return `#${id} due ${trunc(due)}`;
				return id ? `#${id}` : "";
			}
			default:
				return "";
		}
	};

	/** Ordered steps of an assistant turn: the recorded list, or (for chats
	 *  saved before steps existed) synthesized from thinking + tool children. */
	const stepsFor = (node: MsgNode): StepItem[] => {
		if (node.steps?.length) return node.steps;
		const out: StepItem[] = [];
		if (node.thinking) out.push({ kind: "thought", text: node.thinking });
		for (const t of toolChildren(node.id)) {
			out.push({
				kind: "tool",
				tool: t.tool,
				args: t.args,
				done: t.done,
				result: t.result,
			});
		}
		return out;
	};

	const toggleSteps = (assistantId: string) =>
		setExpandedSteps((s) => ({ ...s, [assistantId]: !s[assistantId] }));

	const toggleStepDetail = (key: string) =>
		setExpandedStepDetail((s) => ({ ...s, [key]: !s[key] }));

	const startEdit = (node: MsgNode) => {
		setEditingNodeId(node.id);
		setEditText(node.content);
	};

	const saveEdit = (node: MsgNode) => {
		if (!session) return;
		editMessage(session.id, node.id, editText);
		setEditingNodeId(null);
	};

	/** One step row of an assistant turn — thought (expandable thinking text),
	 *  narration (visible text the model said between tool batches), or tool
	 *  (expandable args/result). */
	const renderStepRow = (
		node: MsgNode,
		s: StepItem,
		i: number,
		key: string,
	): ReactNode => {
		const detailKey = `${node.id}:${i}`;
		const open = !!expandedStepDetail[detailKey];
		if (s.kind === "thought") {
			return (
				<motion.div
					key={key}
					initial={{ opacity: 0, y: 6 }}
					animate={{ opacity: 1, y: 0 }}
					transition={{ duration: 0.18 }}
					style={{ display: "flex", flexDirection: "column" }}
				>
					<button
						className="tool-chip"
						onClick={() => toggleStepDetail(detailKey)}
						title={
							node.thinkingDone
								? "Show chain-of-thought"
								: "Chain-of-thought streaming"
						}
					>
						{node.thinkingDone ? (
							<Brain size={13} />
						) : (
							<Loader2 size={13} className="animate-spin" />
						)}
						<span>{node.thinkingDone ? "Thought" : "Thinking…"}</span>
						<ChevronDown
							size={12}
							style={{
								transform: open ? "rotate(180deg)" : "none",
								transition: "transform 120ms ease",
								opacity: 0.6,
							}}
						/>
					</button>
					{open && (
						<div
							className="tool-detail"
							style={{
								fontStyle: "italic",
								maxHeight: "min(40vh, 320px)",
								overflowY: "auto",
							}}
						>
							{s.text ?? node.thinking ?? ""}
						</div>
					)}
				</motion.div>
			);
		}
		if (s.kind === "narration") {
			// visible narration the model said between tool batches — regular
			// text, not a pill (it reads as the assistant speaking)
			return (
				<motion.div
					key={key}
					initial={{ opacity: 0, y: 6 }}
					animate={{ opacity: 1, y: 0 }}
					transition={{ duration: 0.18 }}
				>
					<p className="step-narration">{s.text}</p>
				</motion.div>
			);
		}
		const purpose = toolPurpose(s.tool ?? "", s.args);
		return (
			<motion.div
				key={key}
				initial={{ opacity: 0, y: 6 }}
				animate={{ opacity: 1, y: 0 }}
				transition={{ duration: 0.18 }}
				style={{ display: "flex", flexDirection: "column" }}
			>
				<button
					className="tool-chip"
					onClick={() => toggleStepDetail(detailKey)}
				>
					{s.done ? (
						<Check size={13} />
					) : (
						<Loader2 size={13} className="animate-spin" />
					)}
					<Wrench size={13} />
					<span>{s.tool}</span>
					{purpose && <span style={{ opacity: 0.6 }}>· {purpose}</span>}
					<span style={{ opacity: 0.6 }}>
						{s.done ? "· done" : "· running"}
					</span>
					<ChevronDown
						size={12}
						style={{
							transform: open ? "rotate(180deg)" : "none",
							transition: "transform 120ms ease",
							opacity: 0.6,
						}}
					/>
				</button>
				{open && (
					<div className="tool-detail">
						{s.args != null && `args:   ${formatDetail(s.args)}\n`}
						{s.done ? `result: ${formatDetail(s.result) || "—"}` : "running…"}
					</div>
				)}
			</motion.div>
		);
	};

	const renderChips = (key: string, kids: MsgNode[]): ReactNode => {
		if (kids.length < 2) return null;
		return (
			<div key={key} className="branch-chips">
				{kids.map((k, i) => (
					<button
						key={k.id}
						className={`branch-chip${activeIds.has(k.id) ? " active" : ""}`}
						onClick={() => setActiveBranch(session!.id, k.id)}
						title="Switch to this branch"
					>
						v{i + 1}
					</button>
				))}
			</div>
		);
	};

	const renderBranchChips = (node: MsgNode): ReactNode =>
		renderChips(`br-${node.id}`, childrenByParent.get(node.id) ?? []);

	const renderMessages = (): ReactNode[] => {
		if (!session) return [];
		const out: ReactNode[] = [];
		// Deleting a conversation's first message rejoins its children to the
		// root, so a forked chat can end up with two starting points. Chips are
		// rendered under a parent, and a root has none, which would leave the
		// other branch on screen nowhere and unreachable.
		const rootChips = renderChips(`br-roots-${session.id}`, rootBranches(session.nodes));
		if (rootChips) out.push(rootChips);
		for (const node of path) {
			const key = `${session.id}-${node.id}`;
			if (node.role === "user") {
				out.push(
					<motion.div
						key={key}
						initial={{ opacity: 0, y: 6 }}
						animate={{ opacity: 1, y: 0 }}
						transition={{ duration: 0.18 }}
						style={{
							display: "flex",
							flexDirection: "column",
							alignItems: "flex-end",
						}}
					>
						{editingNodeId === node.id ? (
							<div
								style={{
									display: "flex",
									flexDirection: "column",
									gap: 6,
									width: "100%",
									maxWidth: 560,
								}}
							>
								<textarea
									className="chat-input-area"
									value={editText}
									onChange={(e) => setEditText(e.target.value)}
									rows={3}
									autoFocus
								/>
								<div
									style={{
										display: "flex",
										gap: 8,
										justifyContent: "flex-end",
									}}
								>
									<button
										className="btn btn-outline btn-sm"
										onClick={() => setEditingNodeId(null)}
									>
										Cancel
									</button>
									<button
										className="btn btn-sm"
										style={{ background: "var(--violet)", color: "#fff" }}
										onClick={() => saveEdit(node)}
										disabled={!editText.trim()}
									>
										Save & re-send
									</button>
								</div>
							</div>
						) : (
							<>
								{node.attachments?.length ? (
									<div className="msg-attachments">
										{node.attachments.map((a) =>
											a.mime && a.mime.startsWith("image/") ? (
												<img
													key={a.id}
													className="msg-image"
													src={api.chatAttachmentUrl(a.id)}
													alt={a.name}
													loading="lazy"
													title={`${a.name} — click to open`}
													onClick={(e) => {
														e.stopPropagation();
														window.open(
															api.chatAttachmentUrl(a.id),
															"_blank",
															"noopener",
														);
													}}
												/>
											) : (
												<span className="msg-attachment" key={a.id}>
													{a.name}
												</span>
											),
										)}
									</div>
								) : null}
								{node.content && <div className="msg-user">{node.content}</div>}
								<div className="msg-actions">
									<button
										className="icon-btn"
										title="Edit (rewind)"
										onClick={() => startEdit(node)}
									>
										<SquarePen size={12} />
									</button>
									<button
										className="icon-btn"
										title="Delete message"
										onClick={() => {
											if (
												!window.confirm(
													"Delete this message? This cannot be undone.",
												)
											)
												return;
											deleteMessage(session.id, node.id);
										}}
									>
										<Trash2 size={12} />
									</button>
								</div>
							</>
						)}
					</motion.div>,
				);
				out.push(renderBranchChips(node));
				continue;
			}

			// assistant — skip mid-turn narration
			if (node.role === "assistant" && node.intermediate) continue;

			if (node.role === "assistant") {
				const steps = stepsFor(node);
				// live while streaming; collapsed into one pill once done (expandable)
				const stepsOpen = !!node.streaming || !!expandedSteps[node.id];
				const nThoughts = steps.filter((s) => s.kind === "thought").length;
				const nTools = steps.length - nThoughts;
				out.push(
					<motion.div
						key={key}
						initial={{ opacity: 0, y: 6 }}
						animate={{ opacity: 1, y: 0 }}
						transition={{ duration: 0.18 }}
						style={{ display: "flex", flexDirection: "column" }}
					>
						{steps.length > 0 && (
							<div className="msg-steps">
								<button
									className="tool-chip"
									onClick={() => {
										if (!node.streaming) toggleSteps(node.id);
									}}
									title={
										node.streaming
											? undefined
											: stepsOpen
												? "Collapse steps"
												: "Expand steps"
									}
									style={{ color: "var(--text-3)" }}
								>
									<Brain size={13} />
									<Wrench size={13} />
									<span>
										{steps.length} step{steps.length === 1 ? "" : "s"}
										{nTools > 0
											? ` · ${nTools} tool call${nTools === 1 ? "" : "s"}`
											: ""}
										{nThoughts > 0
											? ` · ${nThoughts} thought${nThoughts === 1 ? "" : "s"}`
											: ""}
									</span>
									<ChevronDown
										size={12}
										style={{
											transform: stepsOpen ? "rotate(180deg)" : "none",
											transition: "transform 120ms ease",
											opacity: 0.6,
										}}
									/>
								</button>
								{stepsOpen &&
									steps.map((s, i) =>
										renderStepRow(
											node,
											s,
											i,
											`${session.id}-step-${node.id}-${i}`,
										),
									)}
							</div>
						)}
						<div
							className={`msg-assistant${node.streaming ? " streaming" : ""}`}
							onClick={(e) =>
								onCitationClick(e, mergedCitesByNode.get(node.id) ?? node.citations)
							}
						>
							<ChatMd
								content={node.content}
								citations={mergedCitesByNode.get(node.id) ?? node.citations}
								frozen={!busy}
								assetBase={assetBase}
							/>
							{node.streaming && <span className="stream-cursor" />}
						</div>

						<div className="msg-actions">
							{!busy && node.thinkingDone && (
								<button
									className="icon-btn"
									title="Regenerate (forks the conversation)"
									onClick={() => regenerate(session.id, node.id)}
								>
									<RefreshCw size={12} />
								</button>
							)}
							<button
								className="icon-btn"
								title="Delete message"
								onClick={() => {
									if (
										!window.confirm(
											"Delete this message? This cannot be undone.",
										)
									)
										return;
									deleteMessage(session.id, node.id);
								}}
							>
								<Trash2 size={12} />
							</button>
						</div>
					</motion.div>,
				);
				out.push(renderBranchChips(node));
				continue;
			}
		}
		return out;
	};

	useEffect(() => {
		if (!historyOpen && !pickerOpen && !modelOpen) return;
		const close = (e: MouseEvent) => {
			if (historyOpen && !historyRef.current?.contains(e.target as Node))
				setHistoryOpen(false);
			if (pickerOpen && !pickerRef.current?.contains(e.target as Node))
				setPickerOpen(false);
			if (modelOpen && !modelRef.current?.contains(e.target as Node))
				setModelOpen(false);
		};
		document.addEventListener("mousedown", close);
		return () => document.removeEventListener("mousedown", close);
	}, [historyOpen, pickerOpen, modelOpen]);

	// Workspace "Ask AI" button → prefilled prompt lands here and sends
	// `send` is rebuilt whenever `sessions` changes, so this listener must not
	// close over it directly: with deps [courseId] it held a snapshot from
	// whenever the course last changed, so history silently omitted recent
	// turns — or started a new chat when the snapshot had no session yet.
	const sendRef = useRef(send);
	useEffect(() => {
		sendRef.current = send;
	});

	useEffect(() => {
		const h = (e: Event) => {
			const detail = (e as CustomEvent).detail as { text?: string } | undefined;
			const text = detail?.text;
			if (text && sendRef.current(courseId, text)) {
				setInput("");
				resetInputHeight();
			}
		};
		window.addEventListener("campus:ask-ai", h);
		return () => window.removeEventListener("campus:ask-ai", h);
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [courseId]);

	const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
		if (e.key === "Enter" && !e.shiftKey) {
			e.preventDefault();
			if (busy) steerInput();
			else void submit();
		}
		if (e.key === "Escape") {
			// single-Esc exit: close popovers here; the provider's typing
			// branch blurs the input on the same press (bubbles to window)
			setHistoryOpen(false);
			setPickerOpen(false);
			setModelOpen(false);
		}
	};

	const autoGrow = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
		setInput(e.target.value);
		e.target.style.height = "auto";
		e.target.style.height = `${e.target.scrollHeight}px`;
	};

	/** Collapse the textarea back to one line after a send (autoGrow leaves
	 *  it at the grown height, so the box stays tall after sending). */
	const resetInputHeight = () => {
		if (inputRef.current) inputRef.current.style.height = "auto";
	};

	/** While a turn is running, Enter and the send button steer it instead. */
	const steerInput = () => {
		const t = input.trim();
		if (!t) return;
		if (steer(t)) setInput("");
	};

	const submit = async () => {
		if (busy || uploading || (!input.trim() && !selectedFiles.length)) return;
		setUploading(true);
		setUploadError(null);
		try {
			const attachments: ChatAttachment[] = [];
			for (const file of selectedFiles)
				attachments.push(await api.chatUpload(file, courseId));
			if (send(courseId, input, attachments)) {
				setInput("");
				for (const f of selectedFiles) {
					const url = previewUrlsRef.current.get(f);
					if (url) {
						URL.revokeObjectURL(url);
						previewUrlsRef.current.delete(f);
					}
				}
				setSelectedFiles([]);
				resetInputHeight();
			}
		} catch (e) {
			const message = e instanceof Error ? e.message : "Upload failed";
			setUploadError(message);
			console.error("[chat-upload]", e);
		} finally {
			setUploading(false);
		}
	};

	const addFiles = (files: FileList | File[] | null) => {
		if (!files) return;
		const list = Array.isArray(files) ? files : Array.from(files);
		setSelectedFiles((current) => [...current, ...list].slice(0, 8));
	};

	// local object-URL previews for image attachments (revoked on removal)
	const previewUrlsRef = useRef(new Map<File, string>());
	const previewFor = (f: File): string => {
		let url = previewUrlsRef.current.get(f);
		if (!url) {
			url = URL.createObjectURL(f);
			previewUrlsRef.current.set(f, url);
		}
		return url;
	};

	const removeFile = (index: number) => {
		setSelectedFiles((files) => {
			const gone = files[index];
			if (gone) {
				const url = previewUrlsRef.current.get(gone);
				if (url) {
					URL.revokeObjectURL(url);
					previewUrlsRef.current.delete(gone);
				}
			}
			return files.filter((_, i) => i !== index);
		});
	};

	const answerStreaming =
		!!lastAssistant && lastAssistant.streaming && !lastAssistant.intermediate;

	return (
		<div className="chat-wrap" data-kbd-zone="chat">
			<div className="chat-head">
				<div ref={historyRef} style={{ position: "relative" }}>
					<button
						className="icon-btn"
						onClick={() => setHistoryOpen((o) => !o)}
						title="Chat history"
					>
						<History size={15} />
					</button>
					{historyOpen && (
						<div className="popover left">
							<button
								ref={histList.setRef(0)}
								className={`popover-item${histList.cursor === 0 ? " kbd-cursor" : ""}`}
								onClick={() => {
									newChat(courseId);
									setHistoryOpen(false);
								}}
							>
								<SquarePen size={13} style={{ flexShrink: 0 }} />
								New chat
							</button>
							{courseSessions.length > 0 && <div className="popover-divider" />}
							{courseSessions.map((s, i) => (
								<div key={s.id} className="popover-row">
									<button
										ref={histList.setRef(i + 1)}
										className={`popover-item${session?.id === s.id ? " selected" : ""}${histList.cursor === i + 1 ? " kbd-cursor" : ""}`}
										onClick={() => {
											openSession(courseId, s.id);
											setHistoryOpen(false);
										}}
									>
										<span className="popover-title">{s.title}</span>
										<span className="popover-time">
											{fmtRelative(new Date(activityAt(s)).toISOString())}
										</span>
									</button>
									<button
										className="icon-btn popover-delete"
										onClick={() => {
											if (
												!window.confirm(
													`Delete chat "${s.title}"? This cannot be undone.`,
												)
											)
												return;
											deleteSession(s.id);
										}}
										title="Delete chat"
									>
										<Trash2 size={12} />
									</button>
								</div>
							))}
							{courseSessions.length === 0 && (
								<p
									style={{
										margin: "6px 10px",
										fontSize: 12,
										color: "var(--text-3)",
									}}
								>
									No chats yet
								</p>
							)}
						</div>
					)}
				</div>

				{courses && onPickCourse ? (
					<div ref={pickerRef} className="course-picker-anchor">
						<button
							className="scope-pill course-picker-pill"
							style={
								course
									? {
											background: courseColor(course),
											borderColor: "transparent",
											color: "#fff",
										}
									: undefined
							}
							onClick={() => setPickerOpen((o) => !o)}
						>
							{course && (
								<span
									className="dot"
									style={{ background: courseColor(course) }}
								/>
							)}
							<span className="picker-label">
								{course ? course.code : "Select course"}
							</span>
							<ChevronDown size={13} className="picker-chevron" />
						</button>
						{pickerOpen && (
							<div className="popover course-picker">
								{courses.map((c) => (
									<button
										key={c.id}
										className={`popover-item${c.id === courseId ? " selected" : ""}`}
										onClick={() => {
											onPickCourse(c.id);
											setPickerOpen(false);
										}}
										title={`${c.code} — ${c.name}`}
									>
										<span
											className="dot"
											style={{ background: courseColor(c) }}
										/>
										<span className="popover-title">{c.code}</span>
										{c.term && <span className="popover-time">{c.term}</span>}
									</button>
								))}
							</div>
						)}
					</div>
				) : renamingTitle ? (
					<input
						className="chat-head-rename"
						value={renameTitleText}
						autoFocus
						onChange={(e) => setRenameTitleText(e.target.value)}
						onKeyDown={(e) => {
							if (e.key === "Enter" && session) {
								renameSession(session.id, renameTitleText);
								setRenamingTitle(false);
							} else if (e.key === "Escape") {
								setRenamingTitle(false);
							}
						}}
						onBlur={() => {
							if (session) {
								renameSession(session.id, renameTitleText);
								setRenamingTitle(false);
							}
						}}
					/>
				) : (
					<div style={{ minWidth: 0 }}>
						<span
							className="chat-head-title"
							title="Rename chat"
							onClick={() => {
								if (session) {
									setRenamingTitle(true);
									setRenameTitleText(session.title);
								}
							}}
						>
							{session?.title ?? ""}
						</span>
					</div>
				)}

				{session && path.length > 0 ? (
					<button
						className="icon-btn"
						onClick={() => newChat(courseId)}
						title="New chat"
					>
						<SquarePen size={15} />
					</button>
				) : (
					/* keep grid balanced when no new-chat button — same width as
					   the history button so the centred course picker/title stays
					   truly centred on mobile */
					<div aria-hidden style={{ width: 26, flexShrink: 0 }} />
				)}
			</div>

			{/* The pull indicator. Height is driven imperatively from the touch
			    handler (see startRefresh); only the two states that change the
			    wording re-render. */}
			<div
				className="chat-pull"
				ref={pullBarRef}
				data-armed={pullArmed ? "1" : "0"}
				data-refreshing={refreshing ? "1" : "0"}
				role="status"
				aria-live="polite"
			>
				<span>
					{refreshing
						? "Refreshing from server…"
						: pullArmed
							? "Release to refresh"
							: "Pull to refresh"}
				</span>
			</div>
			<div className="chat-scroll" ref={scrollRef}>
				<div className="chat-col">
					{!serverReady ||
					!session ||
					path.length === 0 ||
					session.nodesLoaded === false ? (
						// Until the server list lands, `sessions` holds only this
						// device's localStorage cache — and that cache is missing
						// the LAST TURN, because persist() is skipped while a turn
						// streams. Painting it showed a conversation that stopped
						// partway, anchored to a bottom that then grew as the rest
						// arrived ("the rest of the chat had to load in"). Wait
						// for the server tree instead of showing a partial chat.
						!serverReady || session?.nodesLoaded === false ? (
							// The session list is an index now, so the messages for
							// a chat arrive right after it is opened. A spinner
							// says "loading"; the greeting screen would say "empty".
							sessionsFailed.includes(session?.id ?? "") ? (
								<div className="chat-empty">
									<p className="page-sub" style={{ margin: 0 }}>
										Couldn't load this conversation.
									</p>
									<button
										className="suggestion"
										onClick={() =>
											session && ensureSessionLoaded(session.id)
										}
									>
										Retry
									</button>
								</div>
							) : (
								<div className="chat-empty">
									<Loader2
										size={26}
										className="animate-spin"
										style={{ color: "var(--violet)" }}
										aria-label="Loading conversation"
									/>
								</div>
							)
						) : (
						<div className="chat-empty">
							<div className="logo-mark campus-logo-mark">
								<CampusLogo size={32} />
							</div>
							<p className="greeting">{greeting()}</p>
							<p className="page-sub" style={{ margin: 0 }}>
								Ask about {course ? course.code : "this course"} — deadlines,
								content, or what to study next.
							</p>
							<div className="suggestions">
								{SUGGESTIONS.map((s) => (
									<button
										key={s}
										className="suggestion"
										onClick={() => void send(courseId, s)}
									>
										{s}
									</button>
								))}
							</div>
						</div>
						)
					) : (
						<>
							{renderMessages()}
							{busy && !answerStreaming && (
								<motion.div
									initial={{ opacity: 0, y: 6 }}
									animate={{ opacity: 1, y: 0 }}
									transition={{ duration: 0.18 }}
								>
									<div
										className="thinking-row msg-assistant"
										style={{
											display: "inline-flex",
											alignItems: "center",
											gap: 8,
											fontSize: 13,
											color: "var(--text-2)",
										}}
									>
										<Loader2
											size={14}
											className="animate-spin"
											style={{ color: "var(--violet)" }}
										/>
										Thinking…
									</div>
								</motion.div>
							)}
						</>
					)}
				</div>
			</div>

			<div className="input-dock">
				<div
					className="chat-input"
					onDragOver={(e) => {
						// Only claim the event for file drags, so dragging text into the
						// composer still behaves like normal text dragging.
						if (e.dataTransfer.types.includes("Files")) e.preventDefault();
					}}
					onDrop={(e) => {
						if (e.dataTransfer.files.length) {
							e.preventDefault();
							addFiles(e.dataTransfer.files);
						}
					}}
				>
					<div className="chat-input-main">
						<textarea
							ref={inputRef}
							value={input}
							onChange={autoGrow}
							onKeyDown={onKeyDown}
							onPaste={(e) => {
								// Ctrl+V an image (a screenshot, a copied file) attaches it.
								// Only intervene when the clipboard actually holds files, so a
								// plain text paste is left entirely alone.
								const pasted = Array.from(e.clipboardData.items)
									.filter((it) => it.kind === "file")
									.map((it) => it.getAsFile())
									.filter((f): f is File => f !== null);
								if (pasted.length) {
									e.preventDefault();
									addFiles(pasted);
								}
							}}
							placeholder={
								busy
									? "Steer this answer — it is read at the next step…"
									: `Ask ${course ? course.code : "about this course"}…`
							}
							rows={1}
							disabled={uploading}
							/>
							{steers.length > 0 && (
							<div style={{ display: "flex", flexDirection: "column", gap: 4, padding: "6px 2px" }}>
								{steers.map((s, i) => (
									<div
										key={i}
										style={{ fontSize: 12, fontStyle: "italic", opacity: s.delivered ? 0.55 : 1 }}
									>
										↳ {s.text}{" "}
										<span style={{ opacity: 0.6 }}>
											— {s.delivered ? "read by the model" : "queued"}
										</span>
									</div>
								))}
							</div>
							)}
						{selectedFiles.length > 0 && (
							<div className="attachment-strip">
								{selectedFiles.map((file, i) =>
									file.type.startsWith("image/") ? (
										<button
											type="button"
											className="attach-thumb"
											key={`${file.name}-${i}`}
											onClick={() => removeFile(i)}
											title={`Remove ${file.name}`}
										>
											<img src={previewFor(file)} alt={file.name} />
											<span className="attach-thumb-x">×</span>
										</button>
									) : (
										<button
											type="button"
											className="attachment-chip"
											key={`${file.name}-${i}`}
											onClick={() => removeFile(i)}
											title="Remove file"
										>
											{file.name} ×
										</button>
									),
								)}
							</div>
						)}
						{uploadError && <div className="upload-error">{uploadError}</div>}
						<div className="input-toolbar">
							<input
								ref={fileInputRef}
								type="file"
								hidden
								multiple
								accept="*/*"
								onChange={(e) => {
									addFiles(e.target.files);
									e.currentTarget.value = "";
								}}
							/>
							<button
								className="attach-btn"
								type="button"
								onClick={() => fileInputRef.current?.click()}
								disabled={busy || uploading}
								title="Attach files"
								aria-label="Attach files"
							>
								<Plus size={18} />
							</button>
							<span
								className="ctx-meter"
								title="Context used so far vs the selected model's window"
							>
								{ctxText}
							</span>
							<div style={{ flex: 1 }} />
							<div ref={modelRef} style={{ position: "static" }}>
								<button
									className="scope-pill"
									onClick={() => {
										setModelOpen((o) => !o);
										setModelQuery("");
									}}
									title={effectiveModel ?? "No model"}
								>
									<Cpu size={12} />
									<span
										style={{
											maxWidth: 130,
											overflow: "hidden",
											textOverflow: "ellipsis",
											whiteSpace: "nowrap",
										}}
									>
										{effectiveModel ? shortModel(effectiveModel) : "No model"}
									</span>
									<ChevronDown size={11} />
								</button>
								{modelOpen && (
									<div
										className="popover course-picker"
										style={{
											bottom: "calc(100% + 8px)",
											top: "auto",
											right: 0,
											left: "auto",
											width: 280,
											maxHeight: 330,
											display: "flex",
											flexDirection: "column",
										}}
									>
										<input
											autoFocus
											value={modelQuery}
											onChange={(e) => setModelQuery(e.target.value)}
											onKeyDown={onModelSearchKeyDown}
											placeholder="Search models…"
											className="model-search"
										/>
										<div style={{ overflowY: "auto", flex: 1 }}>
											{filteredModels.length === 0 && (
												<p
													style={{
														margin: "6px 10px",
														fontSize: 12,
														color: "var(--text-3)",
													}}
												>
													{models.length === 0
														? "No models available — configure an LLM endpoint."
														: "No matching models."}
												</p>
											)}
											{filteredModels.map((m, i) => (
												<button
													key={m}
													ref={modelList.setRef(i)}
											className={`popover-item${effectiveModel === m ? " selected" : ""}${modelList.cursor === i ? " kbd-cursor" : ""}`}
												onClick={() => {
												if (session) setSessionModel(session.id, m);
												else setModel(m);
												setModelOpen(false);
											}}
													title={m}
												>
													<span
														className="popover-title"
														style={{
															overflow: "hidden",
															textOverflow: "ellipsis",
														}}
													>
														{m}
													</span>
													{effectiveModel === m && (
														<Check size={13} style={{ flexShrink: 0 }} />
													)}
													<button
														type="button"
														className={`model-pin${pinned.includes(m) ? " pinned" : ""}`}
														title={pinned.includes(m) ? "Unpin" : "Pin to top"}
														onClick={(e) => {
															e.stopPropagation();
															setPinned(
																pinned.includes(m)
																	? pinned.filter((p) => p !== m)
																	: [...pinned, m],
															);
														}}
													>
														<Pin size={12} />
													</button>
												</button>
											))}
										</div>
									</div>
								)}
							</div>
						</div>
					</div>
					<button
						className={`send-btn${busy && !input.trim() ? " stopping" : ""}`}
						onClick={
							busy
								? input.trim()
									? steerInput
									: stop
								: submit
						}
						disabled={
							uploading || (!busy && !input.trim() && !selectedFiles.length)
						}
						aria-label={busy ? (input.trim() ? "Steer this answer" : "Stop generating") : "Send"}
						title={
							busy
								? input.trim()
									? "Send into the running answer (read at the next step)"
									: "Stop generating"
								: "Send"
						}
					>
						{busy && !input.trim() ? (
							<Square size={13} fill="currentColor" />
						) : (
							<ArrowUp size={16} />
						)}
					</button>
				</div>
			</div>
		</div>
	);
}
