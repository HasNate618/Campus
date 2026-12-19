"""SQLite access layer for the sync engine — audited upserts only.

Sync writes: content_nodes, files, assignments, announcements, sync_runs,
courses.brightspace_org_unit_id. All other tables are read-only here
(AI/user writes go through the future API layer, also audited).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema.sql"


class DB:
    def __init__(self, db_path: Path):
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def _migrate(self) -> None:
        """Idempotent column migrations for DBs seeded before schema.sql
        grew new columns (CREATE TABLE IF NOT EXISTS never alters)."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(announcements)")}
        if "body_html" not in cols:
            self.conn.execute("ALTER TABLE announcements ADD COLUMN body_html TEXT")
            self.conn.commit()
        # sync_runs gained mining counters after the table shipped; finish_sync
        # writes them on every run, so an un-migrated DB crashes at the finish.
        rcols = {r[1] for r in self.conn.execute("PRAGMA table_info(sync_runs)")}
        for col in ("events_added", "assignments_added", "grade_values_changed"):
            if col not in rcols:
                self.conn.execute(
                    f"ALTER TABLE sync_runs ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()
        # one file displayed under many topics (module-media pass)
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS file_topics (
                file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                topic_id INTEGER NOT NULL REFERENCES content_nodes(id) ON DELETE CASCADE,
                PRIMARY KEY (file_id, topic_id)
            )""")
        # Grades: schema.sql creates these for a fresh DB, but CREATE TABLE IF
        # NOT EXISTS never runs against a DB that already has the older schema.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS grade_items (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id                   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                brightspace_grade_object_id INTEGER NOT NULL,
                parent_category_id          INTEGER,
                name                        TEXT NOT NULL,
                grade_type                  TEXT,
                weight                      REAL,
                max_points                  REAL,
                is_bonus                    INTEGER NOT NULL DEFAULT 0,
                exclude_from_final          INTEGER NOT NULL DEFAULT 0,
                is_hidden                   INTEGER NOT NULL DEFAULT 0,
                synced_at                   TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(course_id, brightspace_grade_object_id)
            )""")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS grade_values (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                grade_item_id        INTEGER NOT NULL REFERENCES grade_items(id) ON DELETE CASCADE,
                points_numerator     REAL,
                points_denominator   REAL,
                weighted_numerator   REAL,
                weighted_denominator REAL,
                displayed_grade      TEXT,
                comments             TEXT,
                last_modified        TEXT,
                synced_at            TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(grade_item_id)
            )""")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grade_items_course ON grade_items(course_id)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grade_values_item ON grade_values(grade_item_id)")
        # dropbox folder -> grade item id, so a grade links to its assignment
        acols = {r[1] for r in self.conn.execute("PRAGMA table_info(assignments)")}
        if "brightspace_grade_item_id" not in acols:
            self.conn.execute(
                "ALTER TABLE assignments ADD COLUMN brightspace_grade_item_id INTEGER")
        # what was handed in and how it was marked: a read-only mirror of the
        # dropbox submissions endpoint, refreshed on every sync
        if "submissions_json" not in acols:
            self.conn.execute("ALTER TABLE assignments ADD COLUMN submissions_json TEXT")
        # A read that FAILS must never look like a read that succeeded. The
        # error and the timestamp live beside the data so a 403 at term close
        # cannot erase a score, and a dead endpoint cannot look fresh forever.
        if "submissions_error" not in acols:
            self.conn.execute("ALTER TABLE assignments ADD COLUMN submissions_error TEXT")
        if "submissions_synced_at" not in acols:
            self.conn.execute("ALTER TABLE assignments ADD COLUMN submissions_synced_at TEXT")
        # What the LMS said each downloaded file IS, so a resubmission under the
        # same filename is fetched again instead of silently keeping old bytes.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS lms_files (
                path      TEXT PRIMARY KEY,
                file_id   INTEGER,
                size      INTEGER,
                sha256    TEXT,
                etag      TEXT,
                last_modified TEXT,
                synced_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""")
        # Freshness tracking: the LMS's own change signals (LastModifiedDate on
        # the content tree, HTTP validators on enforced URLs) plus the
        # missing-in-LMS stamp. Added after the tables shipped, so existing DBs
        # need ALTERs.
        ncols = {r[1] for r in self.conn.execute("PRAGMA table_info(content_nodes)")}
        for col in ("lms_modified_at", "lms_seen_at", "media_lms_modified_at",
                    "missing_since"):
            if col not in ncols:
                self.conn.execute(f"ALTER TABLE content_nodes ADD COLUMN {col} TEXT")
        fcols = {r[1] for r in self.conn.execute("PRAGMA table_info(files)")}
        if "missing_since" not in fcols:
            self.conn.execute("ALTER TABLE files ADD COLUMN missing_since TEXT")
        lcols = {r[1] for r in self.conn.execute("PRAGMA table_info(lms_files)")}
        for col in ("etag", "last_modified"):
            if col not in lcols:
                self.conn.execute(f"ALTER TABLE lms_files ADD COLUMN {col} TEXT")
        self.conn.commit()
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS chat_attachments (
                id TEXT PRIMARY KEY,
                session_id INTEGER REFERENCES chat_sessions(id) ON DELETE CASCADE,
                original_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                extracted_text TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""")
        # per-session LLM model (NULL = inherit current selection)
        scols = {r[1] for r in self.conn.execute("PRAGMA table_info(chat_sessions)")}
        if "model" not in scols:
            self.conn.execute("ALTER TABLE chat_sessions ADD COLUMN model TEXT")
        if "active_node_id" not in scols:
            self.conn.execute("ALTER TABLE chat_sessions ADD COLUMN active_node_id TEXT")
        # Stable client-side identity for a conversation, so a device that has
        # lost its server id cannot create the same chat twice. Nullable: rows
        # written before this exist and keep working (they are matched by node
        # set at read time instead).
        if "client_key" not in scols:
            self.conn.execute("ALTER TABLE chat_sessions ADD COLUMN client_key TEXT")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_sessions_client_key "
                "ON chat_sessions(client_key) WHERE client_key IS NOT NULL")
            self.conn.commit()
        # Monotonic revision per conversation. Clients used to decide "is my
        # cached tree behind the server?" by comparing wall clocks, including
        # stamps they supplied themselves, so a device whose clock ran a few
        # seconds fast could pin every later save from another device behind
        # its own cache and never refresh again. rev only advances when the
        # server actually writes, which no clock can forge.
        if "rev" not in scols:
            self.conn.execute(
                "ALTER TABLE chat_sessions ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()

        # Conversations used to be one JSON blob per session. Nodes are rows now
        # so that a save can only add or update the nodes it names — see
        # api/chat_nodes.py for why the blob replace lost messages.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS chat_nodes (
                session_id  INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                id          TEXT NOT NULL,
                parent_id   TEXT,
                role        TEXT NOT NULL,
                content     TEXT NOT NULL DEFAULT '',
                position    INTEGER NOT NULL DEFAULT 0,
                data_json   TEXT,
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (session_id, id)
            )""")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_nodes_session ON chat_nodes(session_id)")
        # Exact wire messages each turn sent, keyed by the turn's user node id
        # AND its answer node id (regenerate forks at the answer, so two answer
        # siblings share the user node). Replayed verbatim on later turns so the
        # prompt prefix stays byte-identical and an upstream prefix cache hits —
        # see agent/history.py. It is a cache: an older shape is simply dropped.
        wcols = {r[1] for r in self.conn.execute("PRAGMA table_info(chat_turn_wire)")}
        if wcols and "assistant_node_id" not in wcols:
            self.conn.execute("DROP TABLE chat_turn_wire")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS chat_turn_wire (
                session_id        INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                turn_node_id      TEXT NOT NULL,
                assistant_node_id TEXT NOT NULL,
                seq               INTEGER NOT NULL,
                msg_json          TEXT NOT NULL,
                PRIMARY KEY (session_id, turn_node_id, assistant_node_id, seq)
            )""")
        # single-row client prefs (pinned models)
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS chat_prefs (
                id      INTEGER PRIMARY KEY CHECK (id = 1),
                pinned  TEXT NOT NULL DEFAULT '[]'
            )""")
        self.conn.commit()

    def link_file_topic(self, file_id: int, topic_id: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO file_topics (file_id, topic_id) VALUES (?, ?)",
            (file_id, topic_id))
        self.conn.commit()

    # ── courses ─────────────────────────────────────────────────────────
    def get_course_by_code(self, code: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM courses WHERE code = ?", (code,)
        ).fetchone()

    def get_active_courses(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM courses WHERE is_active = 1 ORDER BY code"
        ).fetchall()

    def link_org_unit(self, course_id: int, org_unit_id: int) -> None:
        self.conn.execute(
            "UPDATE courses SET brightspace_org_unit_id = ?, updated_at = datetime('now') WHERE id = ?",
            (org_unit_id, course_id),
        )
        self.conn.commit()

    # ── content_nodes ───────────────────────────────────────────────────
    def upsert_content_node(self, course_id: int, node: dict) -> int:
        """node keys: brightspace_id, node_type, topic_type, title, description,
        url, due_at, is_hidden, is_locked, sort_order, parent_brightspace_id,
        and optionally lms_modified_at / lms_seen_at.

        lms_modified_at is COALESCEd so a walk that could not confirm a file
        (download failed) leaves the previous timestamp in place for a retry.
        lms_seen_at being present always clears missing_since."""
        parent_id = None
        if node.get("parent_brightspace_id"):
            row = self.conn.execute(
                "SELECT id FROM content_nodes WHERE course_id=? AND brightspace_id=?",
                (course_id, node["parent_brightspace_id"]),
            ).fetchone()
            parent_id = row["id"] if row else None

        self.conn.execute(
            """INSERT INTO content_nodes
               (course_id, parent_id, brightspace_id, node_type, topic_type, title,
                description, url, due_at, is_hidden, is_locked, sort_order,
                lms_modified_at, lms_seen_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(course_id, brightspace_id) DO UPDATE SET
                 parent_id=excluded.parent_id, node_type=excluded.node_type,
                 topic_type=excluded.topic_type, title=excluded.title,
                 description=excluded.description, url=excluded.url,
                 due_at=excluded.due_at, is_hidden=excluded.is_hidden,
                 is_locked=excluded.is_locked, sort_order=excluded.sort_order,
                 lms_modified_at=COALESCE(excluded.lms_modified_at,
                                          content_nodes.lms_modified_at),
                 lms_seen_at=COALESCE(excluded.lms_seen_at,
                                      content_nodes.lms_seen_at),
                 missing_since=CASE WHEN excluded.lms_seen_at IS NOT NULL
                                    THEN NULL ELSE content_nodes.missing_since END,
                 updated_at=datetime('now')""",
            (course_id, parent_id, node["brightspace_id"], node["node_type"],
             node.get("topic_type"), node["title"], node.get("description"),
             node.get("url"), node.get("due_at"),
             int(node.get("is_hidden", False)), int(node.get("is_locked", False)),
             node.get("sort_order", 0),
             node.get("lms_modified_at"), node.get("lms_seen_at")),
        )
        self.conn.commit()
        return self.conn.execute(
            "SELECT id FROM content_nodes WHERE course_id=? AND brightspace_id=?",
            (course_id, node["brightspace_id"]),
        ).fetchone()["id"]

    def content_node_state(self, course_id: int, bs_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT id, lms_modified_at, lms_seen_at, media_lms_modified_at,
                      missing_since
               FROM content_nodes WHERE course_id=? AND brightspace_id=?""",
            (course_id, bs_id)).fetchone()

    def mark_content_node_fetched(self, course_id: int, bs_id: int,
                                  lms_modified_at: str | None) -> None:
        """Record that the node's file is now confirmed current for this LMS
        timestamp, and clear any stale missing flag."""
        self.conn.execute(
            """UPDATE content_nodes
               SET lms_modified_at=?, missing_since=NULL, updated_at=datetime('now')
               WHERE course_id=? AND brightspace_id=?""",
            (lms_modified_at, course_id, bs_id))
        self.conn.commit()

    def mark_content_node_media_synced(self, node_id: int,
                                       lms_modified_at: str | None) -> None:
        self.conn.execute(
            "UPDATE content_nodes SET media_lms_modified_at=? WHERE id=?",
            (lms_modified_at, node_id))
        self.conn.commit()

    def mark_missing_content_nodes(self, course_id: int, seen_bs_ids: set[int],
                                   now: str) -> int:
        """Flag nodes the LMS tree listed before and did not list in this
        complete walk. Only nodes that came from an actual tree walk
        (lms_seen_at IS NOT NULL) participate; synthetic module-media nodes are
        reconciled by their module. Descendants of a missing node (including
        synthetic children) are flagged too. Returns the number newly flagged."""
        rows = self.conn.execute(
            """SELECT id, brightspace_id FROM content_nodes
               WHERE course_id=? AND lms_seen_at IS NOT NULL
                 AND missing_since IS NULL""",
            (course_id,)).fetchall()
        gone = [r for r in rows if r["brightspace_id"] not in seen_bs_ids]
        if not gone:
            return 0
        frontier = [r["id"] for r in gone]
        self.conn.executemany(
            "UPDATE content_nodes SET missing_since=? WHERE id=? AND missing_since IS NULL",
            [(now, i) for i in frontier])
        marked = len(frontier)
        # cascade to children (real subtopics and synthetic module-media nodes)
        while frontier:
            qs = ",".join("?" for _ in frontier)
            kids = self.conn.execute(
                f"""SELECT id FROM content_nodes
                    WHERE parent_id IN ({qs}) AND missing_since IS NULL""",
                frontier).fetchall()
            frontier = [r["id"] for r in kids]
            if frontier:
                self.conn.executemany(
                    "UPDATE content_nodes SET missing_since=? WHERE id=?",
                    [(now, i) for i in frontier])
                marked += len(frontier)
        self.conn.commit()
        return marked

    def refresh_file_missing_flags(self, course_id: int, now: str) -> int:
        """Derive files.missing_since from the nodes they are attached to.

        A file is missing when every node it is attached to (content_node_id
        and/or file_topics links) is missing. Files with no node attachment are
        left to their own source's reconciliation (embedded, attachments)."""
        rows = self.conn.execute(
            """SELECT f.id, f.missing_since,
                      (SELECT COUNT(*) FROM content_nodes cn
                        WHERE cn.id = f.content_node_id) AS has_parent,
                      (SELECT COUNT(*) FROM content_nodes cn
                        WHERE cn.id = f.content_node_id
                          AND cn.missing_since IS NULL) AS current_parent,
                      (SELECT COUNT(*) FROM file_topics ft
                         JOIN content_nodes cn ON cn.id = ft.topic_id
                        WHERE ft.file_id = f.id) AS n_topics,
                      (SELECT COUNT(*) FROM file_topics ft
                         JOIN content_nodes cn ON cn.id = ft.topic_id
                        WHERE ft.file_id = f.id
                          AND cn.missing_since IS NULL) AS current_topics
               FROM files f WHERE f.course_id=?""", (course_id,)).fetchall()
        changed = 0
        for r in rows:
            attached = bool(r["has_parent"] or r["n_topics"])
            if not attached:
                continue
            all_missing = (
                (r["has_parent"] == 0 or r["current_parent"] == 0)
                and (r["n_topics"] == 0 or r["current_topics"] == 0)
                and (r["has_parent"] > 0 or r["n_topics"] > 0)
            )
            want = now if all_missing else None
            if want != r["missing_since"]:
                self.conn.execute(
                    "UPDATE files SET missing_since=? WHERE id=?", (want, r["id"]))
                changed += 1
        self.conn.commit()
        return changed

    def set_file_missing_by_path(self, path: str, missing: bool, now: str) -> None:
        self.conn.execute(
            """UPDATE files SET missing_since=CASE WHEN ? THEN ? ELSE NULL END
               WHERE path=?""",
            (int(missing), now, path))
        self.conn.commit()

    def update_file_meta(self, path: str, sha256: str | None, size: int | None) -> None:
        """Bookkeeping for an in-place rewrite (sync_embedded's link rewrite):
        the bytes on disk changed, the LMS content did not, so processed and
        change deltas stay untouched."""
        self.conn.execute(
            "UPDATE files SET sha256=?, size=?, synced_at=datetime('now') WHERE path=?",
            (sha256, size, path))
        self.conn.commit()

    # ── files ───────────────────────────────────────────────────────────
    def upsert_file(self, course_id: int | None, path: str, kind: str,
                    source: str, sha256: str | None, size: int | None,
                    content_node_id: int | None = None) -> tuple[int, bool, bool]:
        """Returns (file_id, is_new, changed). path unique — sha256 changes = update.

        These two flags used to be conflated: the update branch returned
        `changed` while every caller unpacked it as `is_new`, so a CHANGED file
        was written, counted and logged as NEW, and `files_changed` was never
        recorded once (0 of 150 runs ever had one). Callers now get both.
        """
        existing = self.conn.execute(
            "SELECT id, sha256 FROM files WHERE path = ?", (path,)
        ).fetchone()
        if existing:
            # Only re-queue extraction when the content actually changed:
            # unconditional processed=0 made every sync re-run the VLM
            # extractor over every PDF (unchanged files keep processed).
            changed = existing["sha256"] != sha256
            self.conn.execute(
                """UPDATE files SET sha256=?, size=?, synced_at=datetime('now'),
                   processed=CASE WHEN ?=1 THEN 0 ELSE processed END,
                   content_node_id=COALESCE(?, content_node_id)
                   WHERE id=?""",
                (sha256, size, int(changed), content_node_id, existing["id"]),
            )
            self.conn.commit()
            return existing["id"], False, changed
        cur = self.conn.execute(
            """INSERT INTO files (course_id, path, kind, source, sha256, size, content_node_id, synced_at)
               VALUES (?,?,?,?,?,?,?,datetime('now'))""",
            (course_id, path, kind, source, sha256, size, content_node_id),
        )
        self.conn.commit()
        # lastrowid types as int | None; a brand-new file is both new and changed
        return cur.lastrowid or 0, True, True

    def mark_processed(self, file_id: int) -> None:
        self.conn.execute("UPDATE files SET processed=1 WHERE id=?", (file_id,))
        self.conn.commit()

    def unprocessed_files(self, course_id: int | None = None) -> list[sqlite3.Row]:
        # Two literal statements rather than one built string: the dynamic form
        # reads as an injection sink, and a literal costs nothing here.
        if course_id:
            return self.conn.execute(
                "SELECT * FROM files WHERE processed=0 AND course_id=?",
                (course_id,)).fetchall()
        return self.conn.execute(
            "SELECT * FROM files WHERE processed=0").fetchall()

    # ── announcements ───────────────────────────────────────────────────
    def upsert_announcement(self, course_id: int, ann: dict) -> bool:
        """Returns True if new (not previously seen)."""
        # Truthiness rather than int(): the value arrives in the LMS payload,
        # and int() on a non-numeric string raised instead of just being truthy.
        pinned = 1 if ann.get("is_pinned") else 0
        existing = self.conn.execute(
            "SELECT id FROM announcements WHERE brightspace_id=?",
            (ann["brightspace_id"],)).fetchone()
        if existing:
            self.conn.execute(
                """UPDATE announcements SET title=?, body=?, body_html=?, author=?,
                   posted_at=?, is_pinned=? WHERE id=?""",
                (ann["title"], ann.get("body", ""), ann.get("body_html", ""), ann.get("author"),
                 ann.get("posted_at"), pinned, existing["id"]))
            self.conn.commit()
            return False
        self.conn.execute(
            """INSERT INTO announcements (course_id, title, body, body_html, author, posted_at, is_pinned, brightspace_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (course_id, ann["title"], ann.get("body", ""), ann.get("body_html", ""), ann.get("author"),
             ann.get("posted_at"), pinned, ann["brightspace_id"]))
        self.conn.commit()
        return True

    # ── assignments ─────────────────────────────────────────────────────
    def upsert_course_group(self, course_id: int, category_name: str, group_name: str) -> None:
        """The user's team in a group category (e.g. 'Group 29' in 'Project')."""
        self.conn.execute(
            """INSERT INTO course_groups (course_id, category_name, group_name)
               VALUES (?,?,?)
               ON CONFLICT(course_id, category_name)
               DO UPDATE SET group_name=excluded.group_name""",
            (course_id, category_name, group_name))
        self.conn.commit()

    def set_submissions_state(self, assignment_id: int, error: str | None, synced_at: str) -> None:
        """Record the OUTCOME of a submissions read, separately from its data.

        `submissions_json` is only ever written on success, so a 403 or a broken
        endpoint leaves the last good mirror intact; the error and the timestamp
        say what happened and when.
        """
        self.conn.execute(
            "UPDATE assignments SET submissions_error=?, submissions_synced_at=? WHERE id=?",
            (error, synced_at, assignment_id),
        )
        self.conn.commit()

    def lms_file_state(self, path: str) -> tuple[int | None, int | None]:
        """(file_id, size) the LMS reported when `path` was last downloaded."""
        row = self.conn.execute(
            "SELECT file_id, size FROM lms_files WHERE path=?", (path,)).fetchone()
        return (row["file_id"], row["size"]) if row else (None, None)

    def lms_file_state_full(self, path: str) -> sqlite3.Row | None:
        """Everything the LMS told us about the file at `path`: file_id, size,
        sha256 and the HTTP validators (etag / last_modified)."""
        return self.conn.execute(
            """SELECT file_id, size, sha256, etag, last_modified
               FROM lms_files WHERE path=?""", (path,)).fetchone()

    def record_lms_file(self, path: str, file_id, size, sha256: str | None = None,
                        etag: str | None = None,
                        last_modified: str | None = None) -> None:
        self.conn.execute(
            """INSERT INTO lms_files (path, file_id, size, sha256, etag, last_modified,
                                     synced_at)
               VALUES (?,?,?,?,?,?, datetime('now'))
               ON CONFLICT(path) DO UPDATE SET
                 file_id=excluded.file_id, size=excluded.size,
                 sha256=excluded.sha256, etag=excluded.etag,
                 last_modified=excluded.last_modified,
                 synced_at=excluded.synced_at""",
            (path, file_id, size, sha256, etag, last_modified))
        self.conn.commit()

    def upsert_assignment(self, course_id: int, a: dict) -> tuple[int, bool]:
        """a keys: title, description, due_at, weight, brightspace_folder_id, url,
        rubrics_json, category, group_category, points, attachments_json,
        submissions_json, availability_json, brightspace_grade_item_id.
        Returns (id, is_new).
        Never clobbers user notes."""
        existing = self.conn.execute(
            "SELECT id FROM assignments WHERE course_id=? AND brightspace_folder_id=?",
            (course_id, a["brightspace_folder_id"]),
        ).fetchone()
        if not existing and a.get("brightspace_folder_id") is not None:
            # Adopt a miner-created row (NULL folder id) on whole-token title
            # match, then stamp the folder id so later syncs match directly.
            from sync.mine import _titles_match
            for r in self.conn.execute(
                    "SELECT id, title FROM assignments WHERE course_id=?"
                    " AND brightspace_folder_id IS NULL",
                    (course_id,)).fetchall():
                if _titles_match(a.get("title") or "", r["title"]):
                    existing = r
                    break
        if existing:
            # COALESCE guards mined backfills: a Brightspace NULL must never
            # wipe a due_at/weight the miner filled in (registrar non-NULLs still win).
            # `status` is deliberately NOT touched. It holds user state
            # (submitted/graded/in_progress/extended, written by the agent's
            # mutate_update_assignment), and sync has no LMS status to apply —
            # the INSERT below does not set one either. The previous
            # `status=CASE WHEN status='extended' ... ELSE 'open' END` silently
            # reopened every submitted/graded assignment on every sync, which
            # is why those states never stuck and the rows dropped out of the
            # open-assignment counts.
            self.conn.execute(
                """UPDATE assignments SET title=?, description=?,
                   due_at=COALESCE(?, due_at), weight=COALESCE(?, weight),
                   url=?, rubrics_json=?, category=?, group_category=?, points=?,
                   attachments_json=COALESCE(?, attachments_json),
                   submissions_json=COALESCE(?, submissions_json),
                   availability_json=?,
                   brightspace_folder_id=COALESCE(?, brightspace_folder_id),
                   brightspace_grade_item_id=COALESCE(?, brightspace_grade_item_id),
                   updated_at=datetime('now') WHERE id=?""",
                (a["title"], a.get("description"), a.get("due_at"), a.get("weight"),
                 a.get("url"), a.get("rubrics_json"), a.get("category"),
                 a.get("group_category"), a.get("points"), a.get("attachments_json"),
                 a.get("submissions_json"),
                 a.get("availability_json"), a.get("brightspace_folder_id"),
                 a.get("brightspace_grade_item_id"),
                 existing["id"]),
            )
            self.conn.commit()
            return existing["id"], False
        cur = self.conn.execute(
            """INSERT INTO assignments (course_id, title, description, due_at, weight,
               source, brightspace_folder_id, url, rubrics_json, category,
               group_category, points, attachments_json, submissions_json,
               availability_json, brightspace_grade_item_id)
               VALUES (?,?,?,?,?,'brightspace',?,?,?,?,?,?,?,?,?,?)""",
            (course_id, a["title"], a.get("description"), a.get("due_at"),
             a.get("weight"), a["brightspace_folder_id"], a.get("url"),
             a.get("rubrics_json"), a.get("category"), a.get("group_category"),
             a.get("points"), a.get("attachments_json"), a.get("submissions_json"),
             a.get("availability_json"), a.get("brightspace_grade_item_id")),
        )
        self.conn.commit()
        return cur.lastrowid or 0, True

    # ── grades (read-only projection of the LMS gradebook) ──────────────
    def upsert_grade_item(self, course_id: int, item: dict) -> int:
        """item keys: brightspace_grade_object_id, name, grade_type, weight,
        max_points, parent_category_id, is_bonus, exclude_from_final,
        is_hidden. Returns the grade_items.id.

        A conflict updates the catalog but leaves synced_at alone — that field
        means "last seen from the LMS", and blanket-touching it every run would
        make every row look changed."""
        self.conn.execute(
            """INSERT INTO grade_items (course_id, brightspace_grade_object_id, name,
                   grade_type, weight, max_points, parent_category_id, is_bonus,
                   exclude_from_final, is_hidden)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(course_id, brightspace_grade_object_id) DO UPDATE SET
                   name=excluded.name, grade_type=excluded.grade_type,
                   weight=excluded.weight, max_points=excluded.max_points,
                   parent_category_id=excluded.parent_category_id,
                   is_bonus=excluded.is_bonus,
                   exclude_from_final=excluded.exclude_from_final,
                   is_hidden=excluded.is_hidden,
                   synced_at=datetime('now')""",
            (course_id, item["brightspace_grade_object_id"], item.get("name") or "",
             item.get("grade_type"), item.get("weight"), item.get("max_points"),
             item.get("parent_category_id"), 1 if item.get("is_bonus") else 0,
             1 if item.get("exclude_from_final") else 0,
             1 if item.get("is_hidden") else 0))
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM grade_items WHERE course_id=? AND brightspace_grade_object_id=?",
            (course_id, item["brightspace_grade_object_id"])).fetchone()
        return row["id"] if row else 0

    def upsert_grade_value(self, grade_item_id: int, value: dict) -> bool:
        """value keys: points_numerator, points_denominator, weighted_numerator,
        weighted_denominator, displayed_grade, comments, last_modified.
        Returns True when the value is new or actually changed — that is the
        signal the sync report turns into "Assignment 3 -> 29.5/30"."""
        existing = self.conn.execute(
            "SELECT id, points_numerator, points_denominator, weighted_numerator,"
            " weighted_denominator, displayed_grade, last_modified"
            " FROM grade_values WHERE grade_item_id=?", (grade_item_id,)).fetchone()
        changed = False
        if existing:
            for key in ("points_numerator", "points_denominator", "weighted_numerator",
                        "weighted_denominator", "displayed_grade", "last_modified"):
                if existing[key] != value.get(key):
                    changed = True
                    break
            self.conn.execute(
                """UPDATE grade_values SET points_numerator=?, points_denominator=?,
                   weighted_numerator=?, weighted_denominator=?, displayed_grade=?,
                   comments=?, last_modified=?, synced_at=datetime('now')
                   WHERE grade_item_id=?""",
                (value.get("points_numerator"), value.get("points_denominator"),
                 value.get("weighted_numerator"), value.get("weighted_denominator"),
                 value.get("displayed_grade"), value.get("comments"),
                 value.get("last_modified"), grade_item_id))
        else:
            changed = True
            self.conn.execute(
                """INSERT INTO grade_values (grade_item_id, points_numerator,
                   points_denominator, weighted_numerator, weighted_denominator,
                   displayed_grade, comments, last_modified)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (grade_item_id, value.get("points_numerator"), value.get("points_denominator"),
                 value.get("weighted_numerator"), value.get("weighted_denominator"),
                 value.get("displayed_grade"), value.get("comments"),
                 value.get("last_modified")))
        self.conn.commit()
        return changed

    def drop_missing_grade_items(self, course_id: int, seen_ids: set[int]) -> int:
        """Remove grade items the LMS no longer returns (deleted or regraded
        away). Values cascade. Returns how many were dropped."""
        rows = self.conn.execute(
            "SELECT id, brightspace_grade_object_id FROM grade_items WHERE course_id=?",
            (course_id,)).fetchall()
        gone = [r["id"] for r in rows if r["brightspace_grade_object_id"] not in seen_ids]
        for gid in gone:
            self.conn.execute("DELETE FROM grade_items WHERE id=?", (gid,))
        if gone:
            self.conn.commit()
        return len(gone)

    # ── sync_runs ───────────────────────────────────────────────────────
    def start_sync(self, trigger: str = "manual") -> int:
        # Reap runs left 'running' by a process that died (killed container,
        # crash, reboot). Nothing else ever closes them — finish_sync only runs
        # on a normal or except-path exit — and api/services reads the NEWEST row
        # for status, so a phantom 'running' showed forever (four rows from
        # 2026-08-03 were still open). Repaired, never deleted, matching how
        # every other correction in this project works.
        # The age guard matters: a legitimately long sync (extraction of a large
        # PDF can take 10 minutes) must not be reaped out from under itself.
        self.conn.execute(
            "UPDATE sync_runs SET status='failed', finished_at=datetime('now'), "
            "error=COALESCE(error, 'aborted — no process finished this run') "
            "WHERE status='running' AND started_at < datetime('now','-30 minutes')"
        )
        self.conn.commit()
        cur = self.conn.execute(
            "INSERT INTO sync_runs (trigger) VALUES (?)", (trigger,)
        )
        self.conn.commit()
        return cur.lastrowid or 0

    def finish_sync(self, run_id: int, status: str, **counts) -> None:
        """Record how the run went.

        Column names come from the caller's kwargs, so a stat with no matching
        column used to abort the UPDATE — and with it the whole run, which then
        reported `failed` and 0 courses while the sweep had actually worked. A
        new counter (grade_values_changed) did exactly that on every run for
        three days. Unknown keys are dropped here rather than trusted, so a
        counter added in future degrades to "not recorded" at worst.
        """
        known = {r[1] for r in self.conn.execute("PRAGMA table_info(sync_runs)")}
        unknown = [k for k in counts if k not in known]
        if unknown:
            log.warning("finish_sync: ignoring counters with no column: %s", unknown)
        safe = {k: v for k, v in counts.items() if k in known}
        cols = "".join(f", {k}=?" for k in safe)
        self.conn.execute(
            f"UPDATE sync_runs SET finished_at=datetime('now'), status=?{cols} WHERE id=?",
            (status, *safe.values(), run_id),
        )
        self.conn.commit()

    def audit(self, actor: str, entity: str, entity_id: int | None,
              action: str, detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit_log (actor, entity, entity_id, action, detail) VALUES (?,?,?,?,?)",
            (actor, entity, entity_id, action, json.dumps(detail) if detail else None),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
