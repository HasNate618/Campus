"""Real chat SSE — streams run_turn with tool_start/tool_end/token/done.

run_turn is synchronous (blocking httpx to the LLM endpoint), so it runs in a worker
thread; events flow through an asyncio.Queue into the SSE response.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

router = APIRouter(prefix="/api/chat", tags=["chat"])

# DeepSeek thinking mode: reasoning_content must be re-sent with the next
# call. The frontend's localStorage history doesn't carry it, so the API
# caches the last reasoning per course and injects it into the incoming
# history. Keyed by session_id when provided (server-side persistence),
# else by course_id (single-user, one active chat per course).
_reasoning_cache: dict[tuple, str] = {}


def _inject_reasoning(history: list[dict], key: tuple) -> list[dict]:
    cached = _reasoning_cache.get(key)
    if not cached:
        return history
    out = list(history)
    for m in reversed(out):
        if m.get("role") == "assistant":
            # Never overwrite reasoning that came back with a stored wire record:
            # that message must replay byte-identically or the prefix cache misses.
            m.setdefault("reasoning_content", cached)  # provider passback requirement
            break
    return out


def _store_reasoning(history: list[dict], key: tuple) -> None:
    for m in reversed(history):
        if m.get("role") == "assistant" and (m.get("reasoning") or m.get("reasoning_content")):
            _reasoning_cache[key] = m.get("reasoning") or m.get("reasoning_content")  # type: ignore[assignment]
            return


class ViewContext(BaseModel):
    """What the user has open in the app, as the client reports it.

    Identity and position only — ids and a page number. The server resolves
    the path, title, deadline and status from the database, so a stale or
    wrong client cannot put invented values in front of the model, and an id
    that does not resolve yields no block rather than a guess. See agent/view.py.
    """

    kind: str                            # "content" | "assignment"
    course_id: int | None = None
    file_id: int | None = None
    assignment_id: int | None = None
    page: int | None = None
    page_count: int | None = None


class ChatRequest(BaseModel):
    message: str
    course_id: int | None = None
    history: list[dict[str, Any]] = []
    session_id: int | None = None  # optional server-side persistence
    # Frontend's stable per-conversation id (local UUID). Forwarded as the
    # upstream x-session-id for gateway session affinity — never persisted.
    client_session_id: str | None = None
    model: str | None = None  # LLM model override (default = config)
    branch: str | None = None  # user-node id that starts this turn (fork key)
    # Node ids the client already minted for this turn. The server writes the
    # user message and the reply under these ids, so the turn survives a broken
    # stream, a closed tab, or a save that never fired — and the client's own
    # later save is an UPDATE of these rows rather than a second copy.
    user_node_id: str | None = None
    assistant_node_id: str | None = None
    parent_node_id: str | None = None
    attachments: list[str] = []
    # Character budget for the history payload, derived by the client from the
    # model's context window (lib/chatHistory.budgetForModel). Enforced
    # server-side now, after stored wire records are substituted, so the
    # cleared prefix stays stable across turns.
    budget_chars: int | None = None
    # What the user is looking at, so "explain this" can resolve. Per-turn
    # context only: never persisted with the message.
    view: ViewContext | None = None


def _safe_name(name: str) -> str:
    """A filesystem-safe basename for a user-supplied filename.

    Path components are stripped (so `../../x` cannot escape uploads/) and
    anything outside [A-Za-z0-9._-] becomes `_`. Uniqueness is NOT handled
    here — see services.unique_upload_name, which suffixes only on a collision.
    """
    base = Path(name or "attachment").name
    cleaned = "".join(c if c.isalnum() or c in "._-" else "_" for c in base)
    return (cleaned or "attachment")[:120]


@router.post("/uploads")
async def upload_attachment(course_id: int = Query(...), file: UploadFile = File(...)):
    """Store one chat attachment as a real file in the course workspace.

    Nothing is extracted: bytes land in `<course>/uploads/` and the turn's
    prompt carries a path manifest, so the agent reads the file on demand
    (extract_file, or shell/file tools). Images are still served inline by
    GET /chat/uploads/{id}. Any format is accepted — the workspace, not this
    route, decides what is readable.
    """
    from api import services
    from sync.config import Config
    from sync.db import DB

    cfg = Config.load()
    course = services.get_course(course_id) or {}
    name = _safe_name(file.filename or "attachment")
    mime = (file.content_type or mimetypes.guess_type(name)[0]
            or "application/octet-stream").lower()
    attachment_id = uuid.uuid4().hex
    stored_name = services.unique_upload_name(course, name)

    def reader(n: int) -> bytes:
        # `.file` is the sync spooled temp file; a bounded chunk keeps memory
        # flat regardless of upload size.
        return file.file.read(min(n, 1024 * 1024))

    try:
        stored = await asyncio.to_thread(
            services.workspace_upload, course_id, f"uploads/{stored_name}", reader)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(413 if "too large" in str(e) else 400, str(e))
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise HTTPException(507, "not enough disk space")
        raise HTTPException(500, str(e))
    finally:
        await file.close()

    # Data-root-relative path — the same form extract_file() and the workspace
    # browser use, so the manifest line is directly callable.
    rel = (f"{course.get('term', '')}/"
           f"{str(course.get('code', '')).replace(' ', '')}/uploads/{stored_name}")
    db = DB(cfg.db_path)
    try:
        db.conn.execute(
            "INSERT INTO chat_attachments (id, original_name, mime_type, stored_path, size, sha256) "
            "VALUES (?,?,?,?,?,?)",
            (attachment_id, name, mime, rel, stored["size"], stored["sha256"]),
        )
        db.conn.commit()
    finally:
        db.close()
    return {"id": attachment_id, "name": name, "mime": mime,
            "size": stored["size"], "path": rel}


@router.get("/uploads/{attachment_id}")
async def serve_attachment(attachment_id: str):
    """Serve one stored attachment — inline image previews in the chat UI."""
    try:
        uuid.UUID(attachment_id)
    except ValueError:
        raise HTTPException(400, "malformed attachment id")
    from sync.config import Config
    from sync.db import DB

    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        row = db.conn.execute(
            "SELECT mime_type, stored_path, original_name FROM chat_attachments WHERE id = ?",
            (attachment_id,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "attachment not found")
    mime, stored_path, original_name = row[0], row[1], row[2]
    from api import services
    # New rows store a data-root-relative workspace path; rows written before
    # the unified-upload change stored an absolute path under data/chat_uploads.
    # Accept both so old inline images keep rendering.
    path = Path(stored_path)
    if not path.is_absolute():
        path = services.SCHOOL_ROOT / path
    if not path.is_file():
        raise HTTPException(404, "attachment file missing")
    return FileResponse(path, media_type=mime or "application/octet-stream", filename=original_name)


def _load_attachments(db, cfg, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    clean = list(dict.fromkeys(ids))[:8]
    # One static query per id (no dynamic IN-list): keeps the SQL string
    # constant so caller-controlled ids only ever ride as bound parameters.
    rows = []
    for aid in clean:
        row = db.conn.execute(
            "SELECT id, original_name, mime_type, size, stored_path AS path "
            "FROM chat_attachments WHERE id = ?",
            (aid,),
        ).fetchone()
        if row is not None:
            rows.append(row)
    found = {r["id"] for r in rows}
    if found != set(clean):
        raise HTTPException(404, "One or more attachments were not found")
    return [dict(r) for r in rows]


def _session_attachment_files(db, session_id: int) -> list[dict[str, Any]]:
    """Files attached anywhere earlier in this conversation.

    The attachment manifest used to describe only the CURRENT turn, so on the
    next question the model had no idea the file existed. It answered "the
    assignment PDF has no attachment in my harness records" about a PDF sitting
    in the course workspace, having gone looking in Brightspace records instead.
    The user re-uploaded it and got the same answer, because a re-upload adds a
    new turn whose earlier context is again invisible.

    Name/mime/size/path are stored on the user node, so this needs no extra
    lookup: it reads the tree the session already has.
    """
    out: list[dict[str, Any]] = []
    seen: set = set()
    try:
        rows = db.conn.execute(
            "SELECT data_json FROM chat_nodes WHERE session_id=? AND role='user' "
            "ORDER BY position DESC LIMIT 40", (session_id,)).fetchall()
    except Exception:
        return out
    import json as _json
    for r in rows:
        try:
            data = _json.loads(r[0]) if r[0] else {}
        except _json.JSONDecodeError:
            continue
        for a in (data.get("attachments") or []) if isinstance(data, dict) else []:
            if not isinstance(a, dict):
                continue
            path = a.get("path")
            if not path or path in seen:
                continue
            seen.add(path)
            out.append({
                "id": a.get("id"),
                "original_name": a.get("name") or a.get("original_name") or "file",
                "mime_type": a.get("mime") or a.get("mime_type") or "?",
                "size": a.get("size", "?"),
                "path": path,
                "earlier": True,
            })
    return out


@router.get("/sessions")
def list_sessions(course_id: int | None = None, since: int | None = None,
                  summary: int = 0):
    """Session list. `summary=1` returns metadata only (the index the client
    boots from and refreshes); the default still returns full trees.

    Measured on this database before the split: the full list was 42.6 MB for
    75 sessions (3,693 nodes), and one course alone was 13.4 MB. A phone had to
    pull a whole course's history before it could paint a single chat. The
    metadata for the same 75 sessions is 15 KB, and the tree for one session is
    fetched when it is actually opened.

    Trees are also what made this endpoint slow in a way the client could not
    see: 1.6 s of server time per full fetch, on a mobile link a stalled
    download that the refetch lock then sat on.

    `since` (epoch seconds) returns only the sessions touched after that moment,
    so a device that already holds the history transfers a delta instead of every
    tree. It applies to both shapes.
    """
    from sync.db import DB
    from sync.config import Config
    from api import chat_nodes
    import hashlib
    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        where: list[str] = []
        args: list = []
        if course_id:
            where.append("course_id=?")
            args.append(course_id)
        if since:
            # `updated_at` is 'YYYY-MM-DD HH:MM:SS' holding UTC (sqlite's
            # datetime('now')). Compare as a STRING against the cutoff rendered in
            # the same format and the same zone: lexicographic order is chronological
            # for this format, and it needs no date function whose timezone
            # behaviour differs between builds. (strftime('%s', ...) reads a naive
            # string as LOCAL — on this host it turned 2026-10-22 10:00:00Z into
            # 14:00:00Z, shifting the cutoff by the UTC offset so a phone was told
            # it was up to date when it was a day behind.)
            from datetime import datetime, timezone
            cutoff = datetime.fromtimestamp(int(since), timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S")
            where.append("updated_at > ?")
            args.append(cutoff)
        # The legacy blob is NOT selected here. It is 50 MB of duplicated tree
        # (every session is migrated to chat_nodes rows now) and reading it made
        # the index query 56 ms instead of 24 ms for a 16 KB response. Sessions
        # the migration has not reached are handled by load_tree's own fallback.
        sql = ("SELECT id, course_id, title, model, updated_at, client_key, rev "
               "FROM chat_sessions"
               + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY updated_at DESC")
        rows = db.conn.execute(sql, tuple(args)).fetchall()

        # Identity is the SET OF MESSAGE IDS, not the bytes of the legacy blob.
        # A device that loses its server id re-creates the same conversation on
        # every load; this database accumulated THIRTY-FIVE rows of one chat
        # that way, all holding the same nine node ids, and every device listed
        # all thirty-five (their blobs differ only in key order, so a byte
        # digest kept them all). The node ids are what actually identify a
        # conversation, and they are one cheap grouped query instead of a
        # per-row blob load — which also keeps the summary endpoint O(index).
        digests: dict[int, str] = {}
        per_session: dict[int, list[str]] = {}
        for r in db.conn.execute("SELECT session_id, id FROM chat_nodes "
                                 "ORDER BY session_id, id"):
            per_session.setdefault(r["session_id"], []).append(r["id"])
        for sid, ids in per_session.items():
            digests[sid] = hashlib.md5("\x00".join(sorted(ids)).encode()).hexdigest()

        out = []
        seen: dict = {}
        for r in rows:
            sid = r["id"]
            # Sessions the row migration has not reached still only have the
            # blob. They have no rows, so they get their own key rather than
            # sharing one digest with every other unmigrated session.
            digest = digests.get(sid) or f"legacy:{sid}"
            key = (r["course_id"], r["title"], digest)
            if key in seen:
                # Keep the NEWEST (rows arrive updated_at DESC). The duplicate
                # ROWS are left in place: this only stops them being listed, and
                # GET/PUT by id still work for a client holding one.
                continue
            seen[key] = len(out)
            item = {
                "id": sid, "courseId": r["course_id"], "title": r["title"],
                "model": r["model"],
                "updatedAt": r["updated_at"],
                "nodeCount": len(per_session.get(sid, [])),
                "clientKey": r["client_key"],
                # Monotonic revision: the client compares THIS to the rev it
                # last saw, instead of comparing wall clocks that each device
                # stamps for itself. Sent in the index because deciding what
                # is stale is the index's whole job now.
                "rev": int(r["rev"] or 0),
            }
            if not summary:
                # Nodes are rows now; load_tree falls back to the old blob for
                # any session the migration has not reached.
                tree = chat_nodes.load_tree(db, sid)
                item["nodes"] = tree.get("nodes", [])
                item["activeNodeId"] = tree.get("activeNodeId")
            out.append(item)
        return out
    finally:
        db.close()



class SessionCreate(BaseModel):
    course_id: int | None = None
    title: str = "New chat"
    # Stable identity for THIS conversation as the client knows it. A device that
    # loses its server id (a capped browser cache, a restored backup, a failed
    # save that dropped the id) used to POST again on every load, and one chat
    # accumulated thirty-five server rows holding the same nine messages, so
    # every device showed a different copy of "the same" conversation. With the
    # key, the create is idempotent: the second POST returns the row the first
    # one made.
    client_key: str | None = None


class SessionUpdate(BaseModel):
    title: str | None = None
    nodes: list | None = None
    activeNodeId: str | None = None
    model: str | None = None
    # Client's ms epoch for this session. Accepted and IGNORED: the server stamps
    # updated_at from its own clock now. This field used to be written verbatim,
    # which made freshness a race between devices whose clocks disagree — one
    # fast phone could keep every later desktop save "before" its cached stamp,
    # so that device never refreshed again. Ordering is the server's job, and
    # cross-device freshness is `rev` (see bump_rev in api/chat_nodes.py).
    updatedAt: float | None = None
    # Node ids the client deliberately dropped (edit-and-resend prunes the old
    # descendants). Opt-in on purpose: a save that names no deletions can never
    # shrink a tree, which is how a stale device used to destroy newer turns.
    deletedNodeIds: list[str] | None = None


@router.post("/sessions")
def create_session(body: SessionCreate):
    from sync.db import DB
    from sync.config import Config
    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        # `course_id` is a REAL foreign key (PRAGMA foreign_keys = ON), so an
        # unknown id raises IntegrityError and the client gets a 500 — and a
        # chat that cannot create its server session stays local-only forever
        # and never syncs to another device. Two cases to handle:
        #   0    — the client's sentinel for "no course" (it maps a NULL
        #          course_id to 0), which must become NULL, the schema's
        #          documented general marker.
        #   junk — a course the client still has cached but that no longer
        #          exists (a deleted course). Reject it clearly rather than
        #          crashing, so the client can clear its stale state.
        course_id = body.course_id
        if course_id == 0:
            course_id = None
        key = (body.client_key or "").strip() or None
        if key:
            # Idempotent create. Returning the existing row (rather than a
            # conflict) is what lets the client keep its own uuid and simply
            # adopt the server id it already has — the retry path that used to
            # duplicate the conversation now converges on it.
            existing = db.conn.execute(
                "SELECT id, course_id, title, model, updated_at, rev FROM chat_sessions "
                "WHERE client_key=?", (key,)).fetchone()
            if existing:
                return {"id": existing["id"], "courseId": existing["course_id"],
                        "title": existing["title"], "model": existing["model"],
                        "updatedAt": existing["updated_at"],
                        "rev": int(existing["rev"] or 0),
                        "nodes": [], "activeNodeId": None, "created": False}
        if course_id is not None:
            if not db.conn.execute("SELECT 1 FROM courses WHERE id=?",
                                   (course_id,)).fetchone():
                raise HTTPException(
                    400, f"unknown course_id {course_id} — refresh the course list")
        cur = db.conn.execute(
            "INSERT INTO chat_sessions (course_id, title, nodes_json, client_key) "
            "VALUES (?,?,?,?)",
            (course_id, body.title, "{}", key))
        db.conn.commit()
        sid = cur.lastrowid
        row = db.conn.execute(
            "SELECT id, course_id, title, model, updated_at, rev FROM chat_sessions WHERE id=?",
            (sid,)).fetchone()
        return {"id": row["id"], "courseId": row["course_id"], "title": row["title"],
                "model": row["model"],
                "updatedAt": row["updated_at"], "rev": int(row["rev"] or 0),
                "nodes": [], "activeNodeId": None,
                "created": True}

    finally:
        db.close()


@router.get("/sessions/{sid}")
def get_session(sid: int):
    from sync.db import DB
    from sync.config import Config
    from api import chat_nodes
    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        row = db.conn.execute(
            "SELECT id, course_id, title, model, updated_at, rev FROM chat_sessions WHERE id=?",
            (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "session not found")
        tree = chat_nodes.load_tree(db, sid)
        return {"id": row["id"], "courseId": row["course_id"], "title": row["title"],
                "model": row["model"],
                "updatedAt": row["updated_at"], "rev": int(row["rev"] or 0),
                "nodes": tree.get("nodes", []), "activeNodeId": tree.get("activeNodeId")}
    finally:
        db.close()


@router.put("/sessions/{sid}")
def put_session(sid: int, body: SessionUpdate):
    from sync.db import DB
    from sync.config import Config
    from api import chat_nodes
    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        row = db.conn.execute(
            "SELECT id, title, model, active_node_id FROM chat_sessions WHERE id=?",
            (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "session not found")
        write_model = "model" in body.model_fields_set
        write_active = "activeNodeId" in body.model_fields_set
        # Did anything in the metadata actually change? Opening a conversation
        # saves it back unchanged, and a save used to stamp updated_at
        # unconditionally — so simply READING a chat moved it to "just now" in
        # every other device's list. Only real edits restamp now.
        # `activeNodeId` is deliberately NOT part of this: which branch is open
        # is per-device UI state, not movement in the conversation (the merge
        # code refuses to adopt another device's branch for the same reason).
        meta_changed = (
            (body.title is not None and body.title != row["title"])
            or (write_model and ( body.model or None) != (row["model"] or None))
        )
        # updated_at is the SERVER's clock, not the epoch the client supplied.
        # Accepting the client's was a wall-clock race between devices: a phone
        # whose clock ran a few seconds fast stamped a time in the near future,
        # every later desktop save landed "before" it, and the phone's own
        # cached stamp stayed permanently newer — so it never refreshed again
        # while the desktop kept picking up the phone's turns. Sorting only
        # needs one clock both devices share, and that is the server's. The
        # per-session activity time that client stamps existed to protect still
        # survives, because a save now sends only the sessions that changed.
        # No updated_at here: the restamp belongs to bump_rev, which only runs
        # when the conversation actually moved.
        db.conn.execute(
            "UPDATE chat_sessions SET "
            "  title = COALESCE(?, title), "
            "  active_node_id = CASE WHEN ? THEN ? ELSE active_node_id END, "
            "  model = CASE WHEN ? THEN ? ELSE model END "
            "WHERE id=?",
            (body.title,
             int(write_active),
             body.activeNodeId,
             int(write_model),
             body.model,
             sid))
        db.conn.commit()
        # A save is a per-node UPSERT, never a tree replace. The old statement
        # was `nodes_json = <whatever the client sent>`, so a device holding a
        # stale copy silently overwrote turns another device had written; the
        # nodes it named were fine, the ones it had never seen were gone. Now
        # the only way to remove a node is to name it in deletedNodeIds.
        write_nodes = "nodes" in body.model_fields_set and body.nodes is not None
        counts = {"added": 0, "updated": 0, "removed": 0, "total": 0}
        if write_nodes or body.deletedNodeIds:
            counts = chat_nodes.save_nodes(
                db, sid, body.nodes if write_nodes else None, body.deletedNodeIds)
        if meta_changed and not (counts["added"] or counts["updated"] or counts["removed"]):
            # A rename, a model switch, or a moved branch still counts as
            # movement, and bump_rev is what advances rev and restamps
            # updated_at. save_nodes already bumped when it wrote, so this
            # cannot double-count the same save.
            chat_nodes.bump_rev(db, sid)

        # The pointer is written verbatim above because it may name a node this
        # very save created, so it can only be validated now that the rows are
        # in. A dangling active_node_id is not cosmetic: the client builds the
        # transcript by walking parents up from it, so it renders an EMPTY
        # conversation on every device while the messages sit in the table.
        # A session that still lives only in the legacy blob is left alone: it
        # has no rows to validate against, and rebuilding its snapshot from them
        # would wipe the conversation.
        if chat_nodes.has_nodes(db, sid):
            stored_active = chat_nodes.active_node_id(db, sid)
            safe_active = chat_nodes.safe_active_node(db, sid, stored_active)
            if safe_active != stored_active:
                chat_nodes.set_active_node(db, sid, safe_active)
                # nodes_json is the compatibility snapshot and embeds the
                # pointer, so it must be rebuilt or a rollback path resurrects
                # the bad one.
                chat_nodes.write_snapshot(db, sid)
        now = db.conn.execute(
            "SELECT rev, updated_at FROM chat_sessions WHERE id=?", (sid,)).fetchone()
        # The revision and the server's own timestamp come back with every save,
        # so the saver records what it is now current as. Without them the client
        # had to guess freshness on its own, which is how it drifted from the
        # server in the first place.
        return {"ok": True, "id": sid, "rev": int(now["rev"] or 0),
                "updatedAt": now["updated_at"], **counts}
    finally:
        db.close()


@router.delete("/sessions/{sid}")
def delete_session(sid: int):
    from sync.db import DB
    from sync.config import Config
    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        db.conn.execute("DELETE FROM chat_sessions WHERE id=?", (sid,))
        db.conn.commit()
        return {"ok": True}
    finally:
        db.close()


class PinnedBody(BaseModel):
    pinned: list[str] = []


@router.get("/pinned")
def get_pinned():
    """Pinned model names (single local user) — persisted server-side so they
    survive across devices."""
    from sync.db import DB
    from sync.config import Config

    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        row = db.conn.execute(
            "SELECT pinned FROM chat_prefs WHERE id=1").fetchone()
        if not row:
            return {"pinned": []}
        try:
            return {"pinned": json.loads(row["pinned"]) if row["pinned"] else []}
        except (json.JSONDecodeError, TypeError):
            return {"pinned": []}
    finally:
        db.close()


@router.put("/pinned")
def put_pinned(body: PinnedBody):
    from sync.db import DB
    from sync.config import Config

    cfg = Config.load()
    db = DB(cfg.db_path)
    try:
        db.conn.execute(
            "INSERT INTO chat_prefs (id, pinned) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET pinned=excluded.pinned",
            (json.dumps(list(body.pinned)),))
        db.conn.commit()
        return {"pinned": body.pinned}
    finally:
        db.close()


@router.get("/models")
def list_models():
    """LLM model list for the UI model selector (OpenAI-compatible /models).

    Tries each configured endpoint in cfg.llm_endpoints() order and returns
    the first that answers; this supports both a single llm_url and a
    failover llm_urls list. Falls back to an empty list (with the error) if
    no endpoint is reachable.
    """
    from sync.config import Config
    from agent.chat import llm_headers
    import httpx

    cfg = Config.load()
    endpoints = cfg.llm_endpoints()
    last_err: str | None = None
    for url in endpoints:
        try:
            r = httpx.get(f"{url}/models", headers=llm_headers(cfg), timeout=15)
            r.raise_for_status()
            data = r.json()
            models = []
            contexts: dict[str, int] = {}
            for m in data.get("data", []):
                mid = m.get("id")
                if mid:
                    models.append(mid)
                    if m.get("context_length"):
                        contexts[mid] = int(m["context_length"])
            return {"models": sorted(models), "contexts": contexts}
        except Exception as e:
            last_err = str(e)
    return {"models": [], "error": last_err or "no LLM endpoint configured"}


def _do_turn(req: ChatRequest, emit) -> None:
    """Blocking run_turn + optional persistence. Runs in a worker thread."""
    from agent.chat import run_turn, sanitize_session_id
    from sync.config import Config
    from sync.db import DB

    cfg = Config.load()
    db = DB(cfg.db_path)
    # Reasoning cache keyed per branch (the user node that starts the turn)
    # so forks never cross-contaminate chain-of-thought passback.
    key: tuple = (req.session_id or req.course_id, req.branch or "")
    try:
        # Swap each turn's client reconstruction for the exact bytes that turn
        # sent (when recorded), then bound the payload. Both must happen before
        # the model sees the history: the former is what makes the prompt prefix
        # byte-identical across turns, the latter keeps an over-budget session
        # from being re-cut differently on every turn. See agent/history.py.
        from agent.history import apply_wire_slices, delete_turn_wire, enforce_budget
        prepared = apply_wire_slices(db, req.session_id, req.history)
        # AFTER the substitution: the passback patch lands on whichever message
        # is the last assistant one — a recorded turn's slice replaces the
        # client copy this used to patch — and a recorded turn needs no patch
        # (it already carries its own reasoning_content, or never had one).
        history = prepared.messages
        if not prepared.last_recorded:
            history = _inject_reasoning(history, key)
        # Turn boundaries come from the substitution, not from "every user
        # message": a recorded turn contains the retry instruction / a steer.
        history = enforce_budget(history, req.budget_chars,
                                 turn_starts=prepared.turn_starts)
        # An edit-and-resend reuses the user node id, so a record still stored
        # under (turn, answer) belongs to the superseded turn. Regenerate mints a
        # new answer id, so this leaves the sibling branch's record alone. Drop
        # it now; a successful turn writes a fresh one at the end, a failed one
        # leaves nothing to be replayed by mistake.
        delete_turn_wire(db, req.session_id, req.user_node_id,
                         req.assistant_node_id)
        attachments = _load_attachments(db, cfg, req.attachments)
        # Carry forward files attached earlier in this same conversation: the
        # model should not have to be re-told, and a follow-up question ("walk me
        # through 1.2") arrived with no manifest at all.
        if req.session_id:
            known = {a.get("path") for a in attachments}
            for extra in _session_attachment_files(db, req.session_id):
                if extra.get("path") not in known:
                    attachments.append(extra)
                    known.add(extra.get("path"))
        # The question is stored BEFORE the model runs. It used to be written only
        # after the answer completed, so reloading the page mid-answer lost the
        # question as well: the server had nothing, and the browser's own save is
        # debounced behind the token stream (each token re-arms the timer, so it
        # never fires while an answer is arriving).
        if req.session_id and req.user_node_id:
            try:
                from api import chat_nodes
                chat_nodes.save_nodes(db, req.session_id, [{
                    "id": req.user_node_id,
                    "parentId": req.parent_node_id,
                    "role": "user",
                    "content": req.message,
                    "children": [req.assistant_node_id] if req.assistant_node_id else [],
                    "createdAt": int(time.time() * 1000),
                }])
                chat_nodes.set_active_node(db, req.session_id, req.user_node_id)
            except Exception as e:
                print(f"  [chat] early turn store failed (turn continues): {e!r}", flush=True)
        # Stable per-conversation identity for upstream session affinity:
        # prefer the client's own id, else the server session, else run_turn
        # mints one fresh id for the turn (intra-turn stable only).
        conversation_id = sanitize_session_id(req.client_session_id)
        if conversation_id is None and req.session_id is not None:
            conversation_id = f"campus-chat-{req.session_id}"
        # Steering: what the user typed while this turn was already streaming.
        # The queue is drained by run_turn at a step boundary, so the next model
        # call sees it; each drained text is echoed to the client so the UI can
        # mark it delivered, and attached to the answer node so a reload shows it.
        steered: list[str] = []

        def _drain_steering() -> list[str]:
            if not req.session_id:
                return []
            pending = _STEERING.pop(req.session_id, [])
            for t in pending:
                steered.append(t)
                try:
                    emit("steering", {"text": t})
                except Exception:
                    pass
            return pending

        # Persist the answer AS IT STREAMS.
        #
        # The node was written only after run_turn returned. A provider that stalls
        # for ten minutes (bifrost logged 599-second calls) and then a restart, a
        # closed tab, or a crashed worker lost the entire answer while the tool
        # steps — which are written at their own boundaries — survived. A lab-report
        # turn ended up in the database as ten tool rows and no report.
        #
        # Flush on a timer, on growth, and unconditionally when the turn dies, so
        # what the model produced is readable even if the turn never finishes.
        _part = {"text": "", "at": 0.0, "saved": 0}

        def _flush_partial(force: bool = False) -> None:
            if not (req.session_id and req.assistant_node_id):
                return
            text = _part["text"]
            if not text or (len(text) == _part["saved"] and not force):
                return
            now = time.monotonic()
            if not force and now - _part["at"] < 2.5 and len(text) - _part["saved"] < 500:
                return
            _part["at"], _part["saved"] = now, len(text)
            try:
                from api import chat_nodes
                chat_nodes.save_nodes(db, req.session_id, [{
                    "id": req.assistant_node_id,
                    "parentId": req.user_node_id,
                    "role": "assistant",
                    "content": text,
                    # (no `streaming` flag: it is UI-only and never persisted, so a
                    # reload simply sees a shorter answer rather than a marker)
                    "children": [],
                    "createdAt": int(time.time() * 1000),
                }])
            except Exception as e:
                print(f"  [chat] partial answer save failed (turn continues): {e!r}",
                      flush=True)

        def emit_and_flush(event: str, data) -> None:
            if event == "token":
                _part["text"] += (data or {}).get("text") or ""
                _flush_partial()
            emit(event, data)

        try:
            answer, full_history = run_turn(cfg, db, req.message, course_id=req.course_id,
                                        model=req.model, history=history,
                                        verbose=False, emit=emit_and_flush,
                                        attachments=attachments,
                                        conversation_id=conversation_id,
                                        view=req.view.model_dump() if req.view else None,
                                        steering=_drain_steering,
                                        chat_session_id=req.session_id,
                                        turn_node_id=req.user_node_id,
                                        turn_assistant_id=req.assistant_node_id)
        except BaseException:
            _flush_partial(force=True)
            raise
        _store_reasoning(full_history, key)
        if req.session_id:
            try:
                from agent.chat import store_turn_digest
                items: list = []
                for idx, m in enumerate(full_history):
                    tcs = m.get("tool_calls") if isinstance(m, dict) else None
                    if not tcs:
                        continue
                    res_content = ""
                    nxt = full_history[idx + 1] if idx + 1 < len(full_history) else None
                    if isinstance(nxt, dict) and nxt.get("role") == "tool":
                        res_content = str(nxt.get("content") or "")
                    for tc in tcs:
                        fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                        if not isinstance(fn, dict):
                            fn = {}
                        items.append({"tool": fn.get("name", ""),
                                      "args": fn.get("arguments", {}), "result": res_content})
                        if len(items) >= 8:
                            break
                    if len(items) >= 8:
                        break
                store_turn_digest(db, req.session_id, items[:8])
            except Exception as e:
                print(f"  [chat] turn-digest store failed (turn continues): {e!r}", flush=True)
        if req.session_id:
            # The tree is written here, by the server, not only by the browser.
            # Until now `nodes_json` was entirely client-owned: if the stream
            # broke mid-turn, the tab closed, or the debounced save never fired,
            # the answer existed in chat_messages and nowhere the UI could read
            # it — the turn was simply missing from the conversation. Same ids
            # the client minted, so its later save updates these rows.
            try:
                from api import chat_nodes
                now_ms = int(time.time() * 1000)
                if req.user_node_id:
                    chat_nodes.save_nodes(db, req.session_id, [{
                        "id": req.user_node_id,
                        "parentId": req.parent_node_id,
                        "role": "user",
                        "content": req.message,
                        "children": [req.assistant_node_id] if req.assistant_node_id else [],
                        "createdAt": now_ms,
                    }])
                if req.assistant_node_id:
                    row = {
                        "id": req.assistant_node_id,
                        "parentId": req.user_node_id,
                        "role": "assistant",
                        "content": answer,
                        "children": [],
                        "createdAt": now_ms,
                    }
                    if steered:
                        row["steering"] = steered
                    chat_nodes.save_nodes(db, req.session_id, [row])
                    chat_nodes.set_active_node(db, req.session_id, req.assistant_node_id)
            except Exception as e:
                print(f"  [chat] node store failed (turn continues): {e!r}", flush=True)
            db.conn.execute(
                "INSERT INTO chat_messages (session_id, role, content) VALUES (?,?,?)",
                (req.session_id, "user", req.message))
            db.conn.execute(
                "INSERT INTO chat_messages (session_id, role, content) VALUES (?,?,?)",
                (req.session_id, "assistant", answer))
            db.conn.execute(
                "UPDATE chat_sessions SET updated_at=datetime('now') WHERE id=?",
                (req.session_id,))
            db.conn.commit()
            # First-exchange title from the turn's own model (the first
            # message's model) — never fails the turn, never overwrites a
            # later rename (generation runs once, on the first exchange).
            try:
                from agent.chat import generate_session_title
                title = generate_session_title(db, cfg, req.session_id, req.model,
                                               req.message, answer)
                if title:
                    emit("title", {"title": title})
            except Exception as e:
                print(f"  [chat] title generation failed (turn continues): {e!r}", flush=True)
    finally:
        db.close()


# Steering: a message typed while a turn is already streaming. Keyed by session
# (there is one in-flight turn per conversation) and drained by that turn at a
# step boundary. Deliberately in memory — a steer whose turn has already ended
# has nowhere to go — and the text is persisted onto the answer node once it has
# actually been consumed, so a reload still shows what was said.
_STEERING: dict[int, list[str]] = {}


class SteerRequest(BaseModel):
    session_id: int
    text: str = ""


@router.post("/steer")
def steer(req: SteerRequest) -> dict:
    """Queue a message for the turn that is currently running."""
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty steering message")
    queue = _STEERING.setdefault(req.session_id, [])
    if len(queue) >= 20:
        raise HTTPException(status_code=429, detail="too many pending steering messages")
    queue.append(text[:4000])
    return {"ok": True, "queued": len(queue)}


@router.post("")
async def chat(req: ChatRequest) -> EventSourceResponse:
    queue: asyncio.Queue = asyncio.Queue()
    # emit runs on a worker thread (run_turn is blocking) — asyncio.Queue is
    # NOT thread-safe, so schedule the put on the event loop. Without this
    # the events pile up and the whole stream flushes in one burst at the end
    # (which is why streaming appeared dead).
    loop = asyncio.get_running_loop()

    def emit(event: str, data: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, {"event": event, "data": data})

    async def runner() -> None:
        # CRITICAL (2026-08-03): if _do_turn raises (LLM 400, DB error),
        # the to_thread re-raises here and — without this guard — None is
        # never queued, so the SSE generator blocks on queue.get() forever
        # and the client's spinner never resolves. Always emit an error
        # event, then ALWAYS close the queue.
        try:
            await asyncio.to_thread(_do_turn, req, emit)
        except Exception as e:  # noqa: BLE001 — surface ANY failure to the client
            loop.call_soon_threadsafe(queue.put_nowait, {
                "event": "error", "data": {"message": str(e)}})
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    asyncio.create_task(runner())

    async def gen():
        while True:
            item = await queue.get()
            if item is None:
                break
            yield {"event": item["event"],
                   "data": json.dumps(item["data"], default=str)}

    return EventSourceResponse(gen())
