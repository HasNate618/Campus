import type {
	Announcement,
	Assignment,
	ContentNode,
	Course,
	CourseHub,
	Event,
	FileContent,
	FileRecord,
	CourseGrades,
	GradesOverview,
	SyncRun,
	ViewContext,
	WorkspaceTree,
} from "../types";

const BASE = "/api";

async function get<T>(path: string, timeoutMs?: number): Promise<T> {
	const ctrl = timeoutMs ? new AbortController() : undefined;
	const timer =
		ctrl && timeoutMs ? setTimeout(() => ctrl.abort(), timeoutMs) : undefined;
	try {
		const res = await fetch(`${BASE}${path}`, ctrl ? { signal: ctrl.signal } : undefined);
		if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
		return res.json();
	} finally {
		if (timer) clearTimeout(timer);
	}
}

async function post<T>(path: string, body?: unknown, timeoutMs?: number): Promise<T> {
	const ctrl = timeoutMs ? new AbortController() : undefined;
	const timer =
		ctrl && timeoutMs ? setTimeout(() => ctrl.abort(), timeoutMs) : undefined;
	try {
		const res = await fetch(`${BASE}${path}`, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: body ? JSON.stringify(body) : undefined,
			signal: ctrl?.signal,
		});
		if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
		return res.json();
	} finally {
		if (timer) clearTimeout(timer);
	}
}

async function request<T>(path: string, init: RequestInit): Promise<T> {
	const res = await fetch(`${BASE}${path}`, init);
	if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
	return res.json();
}

export const api = {
	health: () =>
		get<{ status: string; db: boolean; demo?: boolean; chat_ready?: boolean }>(
			"/health",
		),
	// single-password web auth — login returns {ok, status} instead of throwing
	// so the login screen can tell "wrong password" (401) from success. Cookies
	// ride along automatically on same-origin fetches.
	auth: {
		login: async (
			password: string,
		): Promise<{ ok: boolean; status: number }> => {
			const res = await fetch(`${BASE}/auth/login`, {
				method: "POST",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ password }),
			});
			return { ok: res.ok, status: res.status };
		},
		logout: () => post<{ ok: boolean }>("/auth/logout"),
		me: () => get<{ authenticated: boolean }>("/auth/me"),
	},
	courses: (activeOnly = true) =>
		get<Course[]>(`/courses?active_only=${activeOnly}`),
	course: (id: number) => get<Course>(`/courses/${id}`),
	courseHub: (id: number) => get<CourseHub>(`/courses/${id}/hub`),
	contentTree: (id: number) =>
		get<{
			nodes: ContentNode[];
			files: FileRecord[];
			file_topics: { file_id: number; topic_id: number }[];
		}>(`/courses/${id}/content-tree`),
	assignments: (id: number, upcoming = false) =>
		get<Assignment[]>(`/courses/${id}/assignments?upcoming=${upcoming}`),
	assignment: (courseId: number, id: number) =>
		get<Assignment>(`/courses/${courseId}/assignments/${id}`),
	// Global page: every active course in one response (the page's whole point
	// is the comparison, so it must not be N sequential requests).
	grades: () => get<GradesOverview>("/grades"),
	courseGrades: (id: number) => get<CourseGrades>(`/grades/${id}`),
	workspaceTree: (courseId: number) =>
		get<WorkspaceTree>(`/courses/${courseId}/workspace/tree`),
	workspaceRead: (courseId: number, path: string) =>
		get<{ text: string | null; viewable: boolean; asset: string | null }>(
			`/courses/${courseId}/workspace/file?path=${encodeURIComponent(path)}`,
		),
	workspaceWrite: (courseId: number, path: string, content: string) =>
		request<{ path: string; size: number }>(
			`/courses/${courseId}/workspace/file?path=${encodeURIComponent(path)}`,
			{
				method: "PUT",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ content }),
			},
		),
	workspaceDelete: (courseId: number, path: string) =>
		request<{ path: string }>(
			`/courses/${courseId}/workspace/file?path=${encodeURIComponent(path)}`,
			{ method: "DELETE" },
		),
	workspaceMkdir: (courseId: number, path: string) =>
		post<{ path: string }>(
			`/courses/${courseId}/workspace/dir?path=${encodeURIComponent(path)}`,
		),
	workspaceUpload: async (
		courseId: number,
		path: string,
		file: File,
	): Promise<{ path: string; size: number; sha256: string }> => {
		const form = new FormData();
		form.append("file", file);
		const res = await fetch(
			`${BASE}/courses/${courseId}/workspace/upload?path=${encodeURIComponent(path)}`,
			{ method: "POST", body: form },
		);
		if (!res.ok)
			throw new Error(
				(await res.text().catch(() => "")) ||
					`${res.status} ${res.statusText}`,
			);
		return res.json();
	},
	announcements: (courseId?: number, limit = 20) => {
		const q = new URLSearchParams({ limit: String(limit) });
		if (courseId != null) q.set("course_id", String(courseId));
		return get<Announcement[]>(`/announcements?${q}`);
	},
	events: (params?: {
		course_id?: number;
		from_dt?: string;
		to_dt?: string;
	}) => {
		const q = new URLSearchParams();
		if (params?.course_id != null) q.set("course_id", String(params.course_id));
		if (params?.from_dt) q.set("from_dt", params.from_dt);
		if (params?.to_dt) q.set("to_dt", params.to_dt);
		return get<Event[]>(`/events?${q}`);
	},
	eventsNext7: (courseId?: number) => {
		const q = courseId != null ? `?course_id=${courseId}` : "";
		return get<Event[]>(`/events/next-7-days${q}`);
	},
	fileContent: (id: number) => get<FileContent>(`/files/${id}/content`),
	memoryCard: (courseId: number) =>
		get<{ markdown: string }>(`/courses/${courseId}/memory`),
	resolveRef: (
		courseId: number,
		ref: string,
	) =>
		get<{
			kind: string;
			courseId: number;
			nodeId?: number;
			fileId?: number;
			ref?: string;
			isPdf?: boolean;
		}>(`/courses/${courseId}/resolve-ref?ref=${encodeURIComponent(ref)}`),
	syncStatus: () =>
		get<{
			status: string;
			last_run: SyncRun | null;
			token_valid?: boolean;
			auto_sync?: {
				enabled: boolean;
				time: string;
				catch_up: boolean;
				timezone: string;
				last_attempt_date: string | null;
			};
		}>("/sync/status"),
	syncRuns: (limit = 20) => get<SyncRun[]>(`/sync/runs?limit=${limit}`),
	syncLog: (runId: number) =>
		get<{ markdown: string }>(`/sync/runs/${runId}/log`),
	triggerSync: (courseId?: number) =>
		post<{ run_id: number; status: string; message: string }>(
			`/sync/trigger${courseId != null ? `?course_id=${courseId}` : ""}`,
		),
	triggerAuth: () =>
		post<{ status: string; message: string }>("/sync/auth"),
	authStatus: () =>
		get<{ in_progress: boolean }>("/sync/auth/status"),
	digest: () =>
		get<{ generated_at: string; markdown: string; source: string }>(
			"/digest/latest",
		),
	models: () =>
		get<{
			models: string[];
			contexts?: Record<string, number>;
			error?: string;
		}>("/chat/models"),
	chatAttachmentUrl: (id: string) => `${BASE}/chat/uploads/${id}`,
	chatUpload: async (file: File, courseId: number): Promise<ChatAttachment> => {
		const form = new FormData();
		form.append("file", file);
		const res = await fetch(
			`${BASE}/chat/uploads?course_id=${courseId}`,
			{
				method: "POST",
				body: form,
			},
		);
		if (!res.ok)
			throw new Error(
				(await res.text().catch(() => "")) || `${res.status} ${res.statusText}`,
			);
		return res.json();
	},
	// server-side chat sessions (the message tree lives in the DB)
	chatSessions: (courseId?: number, since?: number, summary?: boolean) => {
		const q: string[] = [];
		if (courseId != null) q.push(`course_id=${courseId}`);
		if (since) q.push(`since=${since}`);
		// Metadata only: id, title, model, updatedAt, nodeCount. The full list
		// carries every message tree and measured 42.6 MB (one course alone was
		// 13.4 MB); the index for the same sessions is 15 KB. Sessions are
		// fetched individually when they are opened.
		if (summary) q.push("summary=1");
		// A stalled download must fail rather than hang: the chat refetch holds a
		// lock while this is in flight, so a promise that never settles stops the
		// device syncing for as long as the tab lives.
		return get<ChatServerSession[]>(
			`/chat/sessions${q.length ? `?${q.join("&")}` : ""}`,
			45_000,
		);
	},
	chatSessionCreate: (
		courseId: number | null,
		title: string,
		clientKey?: string,
	) =>
		// A create that never settles keeps savingRef true, which stops this device
		// from saving ANY conversation again for the life of the tab.
		post<ChatServerSession & { created?: boolean }>(
			"/chat/sessions",
			{
				course_id: courseId,
				title,
				// Makes the create idempotent: a device that lost its server id asks
				// again with the same key and gets the row it already made back,
				// instead of creating a second copy of the conversation.
				client_key: clientKey,
			},
			30_000,
		),

	chatSessionGet: (id: number) =>
		// Opening a chat is a user-visible wait, and a hung GET leaves the session
		// spinning with loadingRef stuck. Fail so the view can offer Retry.
		get<ChatServerSession>(`/chat/sessions/${id}`, 45_000),
	chatSessionSave: (
		id: number,
		body: {
			title?: string;
			nodes: unknown[];
			activeNodeId: string | null;
			model?: string | null;
			updatedAt?: number;
			/** Node ids this device dropped on purpose; the only way a save removes. */
			deletedNodeIds?: string[];
		},
	) =>
		// The revision comes back so the caller records what it is current as,
		// and can then tell a real change from a re-save of the same tree.
		put<{ ok: boolean; id: number; rev?: number; updatedAt?: string }>(
			`/chat/sessions/${id}`,
			body,
			// A tree can be a megabyte, so this is generous; the point is that a
			// stalled upload fails instead of wedging the save loop forever.
			30_000,
		),
	chatSessionDelete: (id: number) => del(`/chat/sessions/${id}`),
	/**
	 * Queue a message for the turn that is already streaming. It is read at the
	 * next step boundary, so the user can redirect work in progress instead of
	 * stopping it and starting over.
	 */
	chatSteer: (sessionId: number, text: string) =>
		post<{ ok: boolean; queued: number }>("/chat/steer", { session_id: sessionId, text }),
	// pinned models — persisted server-side (cross-device)
	chatPinnedGet: () => get<{ pinned: string[] }>("/chat/pinned"),
	chatPinnedPut: (pinned: string[]) =>
		put("/chat/pinned", { pinned }),
};

export interface ChatAttachment {
	id: string;
	name: string;
	mime: string;
	size: number;
	// data-root-relative workspace path, e.g. 2026F/CS1100A/uploads/<id>-name
	path: string;
}

export interface ChatServerSession {
	id: number;
	courseId: number | null;
	title: string;
	model?: string | null;
	updatedAt: string;
	/** Absent on a summary (index) response — fetch the session to get them. */
	nodes?: unknown[];
	activeNodeId?: string | null;
	/** Summary responses only. */
	nodeCount?: number;
	clientKey?: string | null;
	/** Monotonic server revision of this conversation's content. The client
	 *  compares it to decide whether its cached tree is behind; wall clocks are
	 *  not consulted, because each device stamps its own. */
	rev?: number;
	created?: boolean;
}

async function put<T = { ok: boolean; id: number }>(
	path: string,
	body: unknown,
	timeoutMs?: number,
): Promise<T> {
	const ctrl = timeoutMs ? new AbortController() : undefined;
	const timer =
		ctrl && timeoutMs ? setTimeout(() => ctrl.abort(), timeoutMs) : undefined;
	try {
		const res = await fetch(`${BASE}${path}`, {
			method: "PUT",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(body),
			signal: ctrl?.signal,
		});
		if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
		return res.json();
	} finally {
		if (timer) clearTimeout(timer);
	}
}

async function del(path: string): Promise<{ ok: boolean }> {
	const res = await fetch(`${BASE}${path}`, { method: "DELETE" });
	if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
	return res.json();
}

/** Wire shape for the current-view context. The API speaks snake_case and the
 *  app camelCase — mapped here like every other field on this request. */
function viewToWire(v: ViewContext) {
	return v.kind === "content"
		? {
				kind: "content",
				course_id: v.courseId,
				file_id: v.fileId,
				page: v.page,
				page_count: v.pageCount,
			}
		: {
				kind: "assignment",
				course_id: v.courseId,
				assignment_id: v.assignmentId,
			};
}

export async function streamChat(
	message: string,
	courseId: number | null,
	onEvent: (event: string, data: unknown) => void,
	history: import("@/lib/chatHistory").WireMessage[] = [],
	model?: string,
	branch?: string,
	attachments: string[] = [],
	signal?: AbortSignal,
	sessionId?: number | null,
	// stable per-conversation id -> server forwards it as upstream x-session-id
	clientSessionId?: string,
	// what the user has open, so a deictic "explain this" resolves to it
	view?: ViewContext | null,
	// Node ids the server stores this turn under, so the answer survives a
	// stream this browser never finishes reading
	assistantNodeId?: string | null,
	parentNodeId?: string | null,
	// History budget in characters, derived from the model's context window.
	// Enforced server-side so the cleared prefix is stable across turns.
	budgetChars?: number | null,
): Promise<void> {
	const res = await fetch("/api/chat", {
		method: "POST",
		headers: {
			"Content-Type": "application/json",
			Accept: "text/event-stream",
		},
		body: JSON.stringify({
			message,
			course_id: courseId,
			history,
			model,
			branch,
			attachments,
			session_id: sessionId ?? null,
			client_session_id: clientSessionId,
			view: view ? viewToWire(view) : null,
			user_node_id: branch ?? null, // `branch` IS the user node id
			assistant_node_id: assistantNodeId ?? null,
			parent_node_id: parentNodeId ?? null,
			budget_chars: budgetChars ?? null,
		}),
		signal,
	});
	if (!res.ok || !res.body) throw new Error("Chat stream failed");

	const reader = res.body.getReader();
	const decoder = new TextDecoder();
	let buffer = "";

	// A dead mobile socket does not reject: the reader simply never resolves.
	// That leaves `busy` true forever, and busy is exactly what suppresses the
	// cross-device index refresh, so the phone freezes in time until reloaded.
	// There is nothing to lose by giving up: the server writes each turn under
	// ids it was sent, and the caller reconciles against the stored answer when
	// a stream fails.
	const IDLE_MS = 90_000;
	const readWithDeadline = () =>
		new Promise<ReadableStreamReadResult<Uint8Array>>((resolve, reject) => {
			let settled = false;
			const timer = setTimeout(() => {
				settled = true;
				reject(new Error(`stream idle for ${IDLE_MS / 1000}s`));
			}, IDLE_MS);
			reader.read().then(
				(value) => {
					if (settled) return;
					settled = true;
					clearTimeout(timer);
					resolve(value);
				},
				(error) => {
					if (settled) return;
					settled = true;
					clearTimeout(timer);
					reject(error);
				},
			);
		});

	while (true) {
		let chunk: ReadableStreamReadResult<Uint8Array>;
		try {
			chunk = await readWithDeadline();
		} catch (e) {
			console.error("[chat-stream] read failed:", e);
			// Release the socket; a cancelled reader on a live stream also tells the
			// server nobody is listening, which is what it needs to stop writing.
			void reader.cancel().catch(() => {});
			throw e;
		}
		const { done, value } = chunk;
		if (done) break;
		buffer += decoder.decode(value, { stream: true });
		// sse-starlette frames are CRLF-separated (\r\n\r\n) — a plain '\n\n'
		// split never matches, so normalize first.
		const parts = buffer.split(/\r?\n\r?\n/);
		buffer = parts.pop() ?? "";
		for (const part of parts) {
			let event = "message";
			const dataLines: string[] = [];
			for (const line of part.split(/\r?\n/)) {
				if (line.startsWith("event:")) event = line.slice(6).trim();
				if (line.startsWith("data:")) dataLines.push(line.slice(5));
			}
			const data = dataLines.join("\n").trim();
			if (data) {
				try {
					onEvent(event, JSON.parse(data));
				} catch {
					onEvent(event, data);
				}
			}
		}
	}
}
