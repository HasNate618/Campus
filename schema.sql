-- school-harness schema — SQLite
-- Source of truth for structured school data. Everything the AI can read
-- and update lives here. All AI/automation mutations go through audit_log.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ── Courses ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS courses (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    code                    TEXT NOT NULL UNIQUE,        -- 'SE 3309A'
    name                    TEXT NOT NULL,               -- 'Database Management Systems'
    term                    TEXT NOT NULL,               -- '2026F' | '2027W'
    instructor              TEXT,                        -- last known instructor
    units                   REAL,                        -- 0.50
    class_nbr               TEXT,                        -- registrar class number
    brightspace_org_unit_id INTEGER,                     -- set by sync
    brightspace_url         TEXT,
    color                   TEXT,                        -- UI accent
    syllabus_path           TEXT,                        -- local markdown path
    notes                   TEXT,
    is_pilot                INTEGER NOT NULL DEFAULT 0,  -- marks first synced fixture
    is_active               INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at              TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Scheduled class meetings (LEC/LAB/TUT) — from registrar, AI-verifiable
CREATE TABLE IF NOT EXISTS course_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('LEC','LAB','TUT')),
    day_of_week INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6), -- 0=Mon
    start_time  TEXT NOT NULL,                           -- '11:30'
    end_time    TEXT NOT NULL,
    room        TEXT,
    section     TEXT
);

-- ── Academic work ──────────────────────────────────────────────────────
-- quiz-me: free-recall receipts (blind-graded). selection_json carries the
-- remaining fact ids of the quiz chain; quiz_id links a whole session so the
-- summary can count grades. These rows are the FSRS (S2) input later.
CREATE TABLE IF NOT EXISTS quiz_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quiz_id TEXT NOT NULL,
    course_id INTEGER,
    fact_id INTEGER,
    question TEXT,
    answer_key TEXT,
    user_answer TEXT,
    grade TEXT,
    feedback TEXT,
    selection_json TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    graded_at TEXT
);

CREATE TABLE IF NOT EXISTS course_groups (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id     INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    category_name TEXT NOT NULL,
    group_name    TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(course_id, category_name)
);

CREATE TABLE IF NOT EXISTS assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    description TEXT,
    due_at      TEXT,                                    -- ISO 8601 local
    weight      REAL,                                    -- % of final grade
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open','in_progress','submitted','graded','extended')),
    source      TEXT NOT NULL DEFAULT 'manual'
                CHECK (source IN ('brightspace','manual','ai','seed')),
    brightspace_folder_id INTEGER,                       -- for submission sync
    brightspace_grade_item_id INTEGER,                   -- folder's GradeItemId (links to grade_items)
    url         TEXT,
    rubrics_json TEXT,                                   -- D2L Assessment.Rubrics payload
    category    TEXT,                                    -- dropbox category name (Project/Labs)
    group_category TEXT,                                 -- group category name (Project)
    points      REAL,                                    -- Assessment.ScoreDenominator (max points)
    attachments_json TEXT,                               -- [{FileId, FileName, Size}]
    submissions_json TEXT,                               -- your/group submission + feedback
    submissions_error TEXT,                              -- why the last read failed (NULL = read ok)
    submissions_synced_at TEXT,                          -- when submissions were last READ
    availability_json TEXT,                              -- {StartDate, EndDate}
    notes       TEXT,                                    -- AI/user annotations (extensions etc)
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS exams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,                           -- 'Midterm 1', 'Final'
    starts_at   TEXT,
    ends_at     TEXT,
    room        TEXT,
    weight      REAL,
    notes       TEXT,
    source      TEXT NOT NULL DEFAULT 'manual'
                CHECK (source IN ('brightspace','manual','ai')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Content / lectures ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS lectures (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id       INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    date            TEXT NOT NULL,                       -- YYYY-MM-DD
    title           TEXT,
    topic           TEXT,                                -- AI-summarized topic
    summary         TEXT,                                -- AI digest (markdown)
    key_points      TEXT,                                -- AI-extracted bullets (markdown)
    slides_path     TEXT,                                -- local pdf/md path
    transcript_path TEXT,                                -- local markdown transcript
    recording_path  TEXT,                                -- audio file
    recording_status TEXT NOT NULL DEFAULT 'none'
                     CHECK (recording_status IN ('none','uploaded','transcribing','transcribed','failed')),
    status          TEXT NOT NULL DEFAULT 'scheduled'
                    CHECK (status IN ('scheduled','attended','missed','cancelled')),
    source          TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('brightspace','recording','manual','ai')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Brightspace content tree (modules / topics) — browse + sync diffs
CREATE TABLE IF NOT EXISTS content_nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id       INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    parent_id       INTEGER REFERENCES content_nodes(id) ON DELETE CASCADE,
    brightspace_id  INTEGER NOT NULL,                    -- D2L content object id
    node_type       TEXT NOT NULL CHECK (node_type IN ('module','topic')),
    topic_type      TEXT CHECK (topic_type IN ('file','link','html','other')),
    title           TEXT NOT NULL,
    description     TEXT,
    url             TEXT,                                -- link topics
    due_at          TEXT,
    is_hidden       INTEGER NOT NULL DEFAULT 0,
    is_locked       INTEGER NOT NULL DEFAULT 0,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    lms_modified_at TEXT,                                -- LastModifiedDate the LMS reported (confirmed current)
    lms_seen_at     TEXT,                                -- last tree walk that listed this node (NULL = synthetic)
    media_lms_modified_at TEXT,                          -- module LastModifiedDate when its media were last checked
    missing_since   TEXT,                                -- absent from a complete walk since; NULL = still in LMS
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (course_id, brightspace_id)
);

-- Files synced from Brightspace / recordings / notes (content-addressed)
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER REFERENCES courses(id) ON DELETE CASCADE,
    content_node_id INTEGER REFERENCES content_nodes(id) ON DELETE SET NULL,
    path        TEXT NOT NULL UNIQUE,                    -- relative to course dir
    kind        TEXT NOT NULL DEFAULT 'other'
                CHECK (kind IN ('slide','reading','handout','assignment','recording','transcript','note','other')),
    source      TEXT NOT NULL DEFAULT 'manual'
                CHECK (source IN ('brightspace','recording','onedrive','manual')),
    sha256      TEXT,                                    -- dedupe / change detection
    size        INTEGER,
    synced_at   TEXT,
    processed   INTEGER NOT NULL DEFAULT 0,              -- 1 = markdown extracted/indexed
    missing_since TEXT,                                  -- no longer in the LMS; kept on disk and in the index
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One file shown under MANY content topics (module-media files: the same Unit
-- PDF is linked from several Readings modules; the file row stays unique —
-- extraction/search run once — these rows just say which topics display it).
CREATE TABLE IF NOT EXISTS file_topics (
    file_id     INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    topic_id    INTEGER NOT NULL REFERENCES content_nodes(id) ON DELETE CASCADE,
    PRIMARY KEY (file_id, topic_id)
);

-- External work homes (Git remotes, OneDrive folders) — not file SoT
CREATE TABLE IF NOT EXISTS work_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('git','onedrive','other')),
    label       TEXT NOT NULL,
    url         TEXT,                                    -- https remote or sharing link
    path        TEXT,                                    -- optional local / rclone path
    notes       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Announcements + news ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS announcements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    body        TEXT,                                    -- plain text (AI digest / fallback)
    body_html   TEXT,                                    -- rich HTML: links + paragraph spacing (UI)
    author      TEXT,
    posted_at   TEXT,
    is_pinned   INTEGER NOT NULL DEFAULT 0,
    brightspace_id INTEGER,                              -- dedupe
    digested_at TEXT,                                    -- when the AI digest last consumed it
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Notes (user + AI) ──────────────────────────────────────────────────
-- NOTE: prose lives in workspace files now ({course}/notes/*.md), not the DB.
-- The notes table was migrated out (see tools/migrate_notes.py) and dropped.
-- File writes are audited via audit_log (actor=ai, head_sha before/after).

-- ── Chat sessions + messages (Phase 3, server-side persistence) ─────────
CREATE TABLE IF NOT EXISTS chat_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER REFERENCES courses(id) ON DELETE CASCADE, -- NULL = general
    title       TEXT NOT NULL DEFAULT 'New chat',
    nodes_json  TEXT,                       -- full message tree (JSON blob)
    model       TEXT,                       -- per-session LLM model; NULL = inherit current selection
    active_node_id TEXT,                    -- which branch the client had open
    client_key  TEXT,                       -- stable client uuid; makes create idempotent
    rev         INTEGER NOT NULL DEFAULT 0, -- monotonic write counter; freshness across devices
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_sessions_client_key
    ON chat_sessions(client_key) WHERE client_key IS NOT NULL;


-- One row per message node: the storage of record for a conversation.
-- chat_sessions.nodes_json is kept only as a compatibility snapshot (see
-- api/chat_nodes.py). A save upserts the nodes it names and cannot touch any
-- other node, which is what the old whole-blob replace got wrong: a client
-- holding a stale copy rewrote the tree and destroyed turns another device had
-- written. `position` is the node's index among its siblings (children arrays
-- are derived, never stored).
CREATE TABLE IF NOT EXISTS chat_nodes (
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
);
CREATE INDEX IF NOT EXISTS idx_chat_nodes_session ON chat_nodes(session_id);

-- Exact wire messages each turn sent to the model, keyed by the user node id
-- that started the turn. The client's tree reconstruction cannot reproduce them
-- byte-for-byte (provider tool-call ids, JSON formatting of tool results,
-- narration/reasoning, server-appended context), and a prefix cache breaks at
-- the first divergent token — so later requests replay these rows verbatim.
-- See agent/history.py.
CREATE TABLE IF NOT EXISTS chat_turn_wire (
    session_id        INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    turn_node_id      TEXT NOT NULL,   -- the user node that started the turn
    assistant_node_id TEXT NOT NULL,   -- the answer node (siblings on regenerate)
    seq               INTEGER NOT NULL,
    msg_json          TEXT NOT NULL,
    PRIMARY KEY (session_id, turn_node_id, assistant_node_id, seq)
);

-- Single-row client prefs (pinned models). id is pinned to 1 (one local user).
CREATE TABLE IF NOT EXISTS chat_prefs (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    pinned    TEXT NOT NULL DEFAULT '[]'    -- JSON array of pinned model names
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('user','assistant','tool')),
    content     TEXT NOT NULL DEFAULT '',
    tool_name   TEXT,                       -- set when role='tool'
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    digested_at TEXT  -- set when the sync digest scans this message (chat-memory net)
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id);

-- ── AI-extracted durable facts ("memory") ──────────────────────────────
-- The AI writes small verifiable facts here after every sync/lecture.
-- Unified memory: course_id NULL = cross-course fact.
CREATE TABLE IF NOT EXISTS memory_facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER REFERENCES courses(id) ON DELETE CASCADE, -- NULL = general
    fact        TEXT NOT NULL,                            -- single-sentence fact
    category    TEXT NOT NULL DEFAULT 'general'
                CHECK (category IN ('general','scheduling','grading','course-policy',
                                    'prof-note','exam','assignment','logistics')),
    confidence  REAL NOT NULL DEFAULT 0.5,                -- AI self-assessed
    source      TEXT NOT NULL,                            -- 'sync:2026-09-10', 'lecture:2026-09-12', 'user'
    is_active   INTEGER NOT NULL DEFAULT 1,               -- soft delete / superseded
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Calendar events (in-app SoT; ICS export optional later) ─────────────
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER REFERENCES courses(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('class','assignment','exam','personal')),
    title       TEXT NOT NULL,
    starts_at   TEXT NOT NULL,
    ends_at     TEXT,
    all_day     INTEGER NOT NULL DEFAULT 0,
    notes       TEXT,
    ics_uid     TEXT UNIQUE,                              -- stable across regenerations
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Sync audit ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sync_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at          TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at         TEXT,
    status              TEXT NOT NULL DEFAULT 'running'
                        CHECK (status IN ('running','ok','partial','failed')),
    trigger             TEXT NOT NULL DEFAULT 'manual'
                        CHECK (trigger IN ('manual','cron','web','digest')),
    courses_processed   INTEGER NOT NULL DEFAULT 0,
    files_new           INTEGER NOT NULL DEFAULT 0,
    files_changed       INTEGER NOT NULL DEFAULT 0,
    announcements_new   INTEGER NOT NULL DEFAULT 0,
    facts_added         INTEGER NOT NULL DEFAULT 0,
    grade_values_changed INTEGER NOT NULL DEFAULT 0,
    pdfs_extracted      INTEGER NOT NULL DEFAULT 0,
    events_added        INTEGER NOT NULL DEFAULT 0,
    assignments_added   INTEGER NOT NULL DEFAULT 0,
    log_path            TEXT,
    error               TEXT
);

-- ── Grades (read-only projection of the LMS gradebook) ──────────────
-- grade_items is the catalog (stable, includes ungraded items); grade_values
-- is one row per item that has a score. Split so "exists but ungraded" is a
-- missing value row rather than a column that is null for two reasons.
-- parent_category_id and weight mirror D2L verbatim: an item inside a category
-- reports its WITHIN-category share, and the category object carries the
-- course-level contribution. Summing nested items double-counts.
CREATE TABLE IF NOT EXISTS grade_items (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id                   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    brightspace_grade_object_id INTEGER NOT NULL,
    parent_category_id          INTEGER,                -- D2L CategoryId; NULL/0 = top-level
    name                        TEXT NOT NULL,
    grade_type                  TEXT,                   -- numeric|category|text|other
    weight                      REAL,                   -- within-category share, or course weight
    max_points                  REAL,
    is_bonus                    INTEGER NOT NULL DEFAULT 0,
    exclude_from_final          INTEGER NOT NULL DEFAULT 0,
    is_hidden                   INTEGER NOT NULL DEFAULT 0,
    synced_at                   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(course_id, brightspace_grade_object_id)
);

CREATE TABLE IF NOT EXISTS grade_values (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    grade_item_id        INTEGER NOT NULL REFERENCES grade_items(id) ON DELETE CASCADE,
    points_numerator     REAL,
    points_denominator   REAL,
    weighted_numerator   REAL,
    weighted_denominator REAL,
    displayed_grade      TEXT,
    comments             TEXT,
    last_modified        TEXT,                          -- LMS timestamp, drives change detection
    synced_at            TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(grade_item_id)
);

CREATE INDEX IF NOT EXISTS idx_grade_items_course ON grade_items(course_id);
CREATE INDEX IF NOT EXISTS idx_grade_values_item ON grade_values(grade_item_id);

-- Every mutation by AI/user tooling — reversible + auditable
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL DEFAULT (datetime('now')),
    actor       TEXT NOT NULL CHECK (actor IN ('system','ai','user','sync')),
    entity      TEXT NOT NULL,                            -- 'assignment', 'memory_facts'...
    entity_id   INTEGER,
    action      TEXT NOT NULL,                            -- 'create','update','extend','note'
    detail      TEXT                                      -- JSON before/after
);

CREATE INDEX IF NOT EXISTS idx_assignments_due ON assignments(due_at);
CREATE INDEX IF NOT EXISTS idx_lectures_course_date ON lectures(course_id, date);
CREATE INDEX IF NOT EXISTS idx_memory_course ON memory_facts(course_id);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(starts_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_announcements_bsid
    ON announcements(brightspace_id);
CREATE INDEX IF NOT EXISTS idx_content_nodes_course ON content_nodes(course_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_files_course ON files(course_id);
CREATE INDEX IF NOT EXISTS idx_work_links_course ON work_links(course_id);
CREATE INDEX IF NOT EXISTS idx_announcements_bs ON announcements(course_id, brightspace_id);
