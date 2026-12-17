# Campus — Design

Personal AI course brain: syncs a university LMS, builds a structured local
knowledge base, and answers course questions from *synced data only* with an
agent harness. Priority: **explain content** → **grounded course facts** →
**help with work**.

## Goals

1. Answer questions from real course materials (slides, digests, notes) with citations.
2. Know schedule, deadlines, announcements; allow audited AI/user edits (e.g. “extended by 2 days”).
3. Point at work where it lives (Git for code, cloud docs for documents) — the harness is not the only filesystem.

## Architecture

**Structured spine (SQLite) + content on disk + semantic search over markdown.**
AI reads freely; writes only through audited APIs (`audit_log`).

```
Inputs                          Harness                         Agent
───────                         ───────                         ─────
LMS sync (custom)          →   SQLite spine                →   harness_* / content_* / mutate_*
Lecture recordings (later) →   {data_root}/{term}/{code}/…  →   semantic search
Cloud docs mirror          →   vector index                →   web tools (default)
Git work_links (URLs)      →   audit_log
```

The LMS MCP is **not** a runtime dependency. Sync is a custom worker. Chat
answers LMS questions from **synced harness data only**.

### Work surfaces

| Kind | Canonical home | Harness role |
|------|----------------|--------------|
| Course materials, digests, transcripts, memory | Disk + SQLite | Owns |
| Coding / SE projects | Git | `work_links` only |
| Word/Excel/PPT | Cloud / Office web | Mirror for search; edit elsewhere |
| Quick / AI notes | Harness markdown | Owns |

### LMS sync

Opt-in daily checker plus manual trigger. One guarded full sync/day; no continuous scraping.

1. Playwright + MFA → own token file (survive restarts).
2. LMS REST API: enrollments, content tree, file download, dropbox, news, syllabus.
3. sha256 change detection → `{data_root}/{term}/{code}/…`
4. PDF extractor → markdown beside PDFs (fast path: embedded text layer; fallback: OCR/VLM).
5. Deterministic run log → `sync_logs/runs/{date}/{run_id}.md`; separate bounded-card digest → `sync_logs/digest.md` (one optional LLM call, server-owned links) + push notification.

### Pipelines

| Job | Trigger | Notes |
|-----|---------|--------|
| LMS sync + operational log | Manual or daily auto-sync | Settings: enabled, time, catch-up; one non-overlapping full sync |
| Morning digest | Same sync run | Bounded cards + optional LLM; deterministic fallback |
| Knowledge cleanup | Scheduled | Upsert/supersede `memory_facts` |
| Cloud mirror | Timer | Not deadline source of truth |
| Lecture digest | Upload + whisper/embed | Later phase |

### Datetime

Every AI call injects: local now, active term(s), timezone, next 7 days of `events`.

### Calendar

In-app `events` is source of truth (v1). Materialize from `course_sessions`
(which may be imported from an ICS feed), assignment/exam dues, personal
notes. No external calendar required as primary.

### Agent tools (v1)

- `harness_*`, `content_*`, `mutate_*`, semantic search
- web search/read via a pluggable MCP tool
- Future MCPs pluggable; **no LMS MCP** — everything comes from synced data

### Viewing images

A picture reaches a multimodal model as a picture, not as OCR text: there is no
OCR step and no separate vision tool. `content_read_file` on an image file
(PNG/JPG) returns the bytes for the harness to attach, and reading a PDF page
(`pages="4"`, or `as_image=true` on a slide deck's `.md` for its `.pdf` twin)
renders that page to PNG (`agent/images.py`). `run_turn` lifts the base64 out
of the tool result into an `image_url` content part on a follow-up user message
right after the tool result, so the model looks at the pixels itself. Raw
base64 never enters the tool message text or the stored node; the wire record
keeps the image part, so a replay stays byte-identical for the prompt cache.
Renders are capped (4 pages per call, longest side 1568 px), and the history
budget charges a picture as a fixed token estimate rather than its base64
length.

### Inline references

Two kinds, split by what they point at:

| Marker | Points at | Opens |
| --- | --- | --- |
| `[cite:N]` | course material (files, announcements, modules) | Content tab — PDF page, node |
| `[[file:<data-root-relative path>]]` | a workspace file (`uploads/`, `notes/`, `work/`) | Workspace tab, file selected |

`[cite:N]` ids are minted server-side (`CitationRegistry`), so the model can
only cite material it actually read. `[[file:…]]` is written directly by the
model, so it can reference any path it can name; a path that resolves in the
corpus routes to the Content tab anyway, so a wrong choice still lands
somewhere sensible.

### Prompt prefix and caching

Upstream gateways cache the longest shared token prefix of a request, so every
byte before the new turn has to be identical to last turn's request:

- `build_system_prompt` holds only slow-changing state (identity, rules,
  environment, course scope, memory card, upcoming events). It is rebuilt from
  live DB data every turn, so it is still current — it just only changes bytes
  when the data does.
- Per-turn context (`build_turn_context`: the clock, the current view) travels
  with the *current user message*, after the system prompt and the transcript.
  The system message sits ahead of the transcript, so per-turn content there
  invalidates the whole conversation.
- Each turn's exact wire messages are stored in `chat_turn_wire` keyed by the
  turn's user node id, and later requests replay them verbatim instead of
  rebuilding from the client's node tree (`agent/history.py`). The tree cannot
  reproduce provider tool-call ids, tool-result JSON formatting, narration or
  `reasoning_content`, server-appended context, or multi-iteration interleaving.
- History budgeting (clear oldest tool results, then drop oldest turns) is
  enforced server-side and batched, so the cleared frontier does not move on
  every turn.

### UI direction

Hybrid: **course hubs** (browse real content) + **chat rail** (context-aware).
Not chat-only.

Light IA: course switcher · sync status · timetable · Today / Course hub /
Calendar / Chat. PWA.

## Data entities

See [DATA_MODEL.md](DATA_MODEL.md) and `schema.sql`.

Core: `courses`, `course_sessions`, `assignments`, `exams`, `lectures`,
`files`, `content_nodes`, `announcements`, `notes`, `memory_facts`, `events`,
`work_links`, `sync_runs`, `audit_log`.

## Phases

| Phase | Deliverable |
|-------|-------------|
| **H0** | Docs + schema + seed |
| **H1** | Custom LMS auth + sync + AI sync log + push notification; pilot course end-to-end |
| **H2** | FastAPI + web UI (Sync, browse, timetable, chat + datetime + web tools) |
| **H3** | Semantic search (embed/rerank) + knowledge cleanup cron |
| **H4** | Cloud docs mirror + `work_links` usage |
| **H5** | Lecture upload/transcribe/digest |

Stack: FastAPI + React/TS, SQLite WAL, semantic search over chunks.

## Non-goals (v1)

- Grade calculator
- Chat-app bot
- Word editing / iframe office
- Continuous background LMS scraping (one opt-in daily sync is supported)
- Course content or solutions in git
- Another chat UI as primary surface

## Portability

Everything environment-specific lives in `config.yaml` (gitignored) or
`CAMPUS_*` env vars: LMS base URL, credentials, data root, service URLs,
model, term dates. The repo ships `config.example.yaml` + `seed/courses.example.json`
with sample data so a fresh clone runs without any personal configuration.

Settings a user would change are also editable in the app: the Settings panel
writes `settings.yaml` next to the DB, and that layer wins over both
`config.yaml` and env vars (`Config.load`). Paths and passwords are not part of
it — they stay deploy-time.

## Open (implementer may decide)

- Term start/end dates for event materialization (config `term_dates`)
- Embedding store choice
- Lecture capture: app vs upload-only API
