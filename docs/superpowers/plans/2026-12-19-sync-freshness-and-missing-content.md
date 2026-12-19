# Sync freshness and missing-marking Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every sync path re-detect changed Brightspace material from LMS metadata and flag material the LMS no longer lists, without deleting anything.

**Architecture:** Store the LMS's own freshness metadata (`content_nodes.lms_modified_at`, `lms_seen_at`, `media_lms_modified_at`, `missing_since`; `files.missing_since`; HTTP validators on `lms_files`) during the existing walks, gate each download on a mismatch, and reconcile missing flags after a complete walk. Existing `upsert_file` change plumbing handles rewriting, re-extraction and re-indexing.

**Tech Stack:** Python 3.12, SQLite, httpx, pytest; React/TypeScript for the web badge.

**Spec:** `docs/superpowers/specs/2026-12-19-sync-freshness-and-missing-content-design.md`

## Global Constraints

- Never delete local files, SQLite rows, or search-index entries for material removed from the LMS — only set `missing_since`.
- Missing flags are computed only from a complete walk (no module-structure fetch failures for that course).
- A download that fails must not record the new LMS metadata (so the next sync retries).
- When the LMS timestamp is `null`, fall back to fetch-and-sha-compare.
- Existing tests must stay green; keep `upsert_file`'s `(id, is_new, changed)` contract.

## Review Focus

- A module-structure fetch fails mid-walk: nodes under it must NOT be flagged missing.
- A file topic whose fetch fails (403/timeout/oversize) keeps its old `lms_modified_at`.
- A missing node reappears: `missing_since` clears and its file clears too.
- An HTML page rewritten by `sync_embedded` must not look "changed" on the next sync, and the next sync (links already `/api/assets`) must not mark its embedded files missing.
- A tenant returning null `LastModifiedDate`: file still fetch-and-compares.

---

### Task 1: Schema + DB layer

**Files:**
- Modify: `schema.sql`, `sync/db.py`
- Test: `tests/test_sync_freshness_db.py`

**Interfaces:**
- `DB.upsert_content_node(course_id, node) -> int` — honors optional `lms_modified_at` (COALESCE), `lms_seen_at` (sets and clears `missing_since`).
- `DB.content_node_state(course_id, bs_id) -> sqlite3.Row | None` — `id, lms_modified_at, missing_since, media_lms_modified_at`.
- `DB.mark_content_node_fetched(course_id, bs_id, lms_modified_at) -> None`.
- `DB.mark_content_node_media_synced(node_id, lms_modified_at) -> None`.
- `DB.mark_missing_content_nodes(course_id, seen_bs_ids, now) -> int` — only `lms_seen_at IS NOT NULL`, cascades to children.
- `DB.refresh_file_missing_flags(course_id, now) -> int`.
- `DB.set_file_missing_by_path(path, missing, now) -> None`.
- `DB.update_file_meta(path, sha256, size) -> None` — no `processed`/delta side effects.
- `DB.lms_file_state_full(path) -> sqlite3.Row | None` — `file_id, size, sha256, etag, last_modified`.
- `DB.record_lms_file(path, file_id, size, sha256=None, etag=None, last_modified=None)`.

- [ ] Write failing tests for each method; run to see them fail.
- [ ] Add columns to `schema.sql` and idempotent `ALTER TABLE` migrations in `DB._migrate`.
- [ ] Implement methods; run tests green.
- [ ] Commit.

### Task 2: Content-walk freshness + missing reconciliation

**Files:**
- Modify: `sync/sync.py` (`sync_content`, `_download_topic_file`)
- Test: `tests/test_sync_freshness_content.py`

**Interfaces:**
- `_download_topic_file(course_id, org_unit, topic_id, title, content_dir, path_parts, force=True, lms_modified_at=None) -> bool`
- `sync_content` records `lms_seen_at`/`lms_modified_at`, fetches only on mismatch/null/local-missing, calls `mark_missing_content_nodes` + `refresh_file_missing_flags` when no structure failure was recorded during the course walk.

- [ ] Failing test: unchanged timestamp + local file exists -> no download requested.
- [ ] Failing test: changed timestamp -> re-download overwrites, `files_changed` incremented, `processed=0`.
- [ ] Failing test: null timestamp -> fetch + sha compare.
- [ ] Failing test: fetch error keeps old `lms_modified_at` so next sync retries.
- [ ] Failing test: node absent from a clean walk -> `missing_since` set; file attached to it flagged; reappearing clears.
- [ ] Failing test: structure failure during walk -> nothing flagged missing.
- [ ] Implement; green.
- [ ] Commit.

### Task 3: Embedded + module media gating, rewrite bookkeeping, `.doc` fix

**Files:**
- Modify: `sync/sync.py` (`sync_embedded`, `sync_module_media`, `_extract_doc`)
- Test: `tests/test_sync_freshness_media.py`

- [ ] Failing test: embedded file whose HEAD validators match stored `lms_files` row -> no GET body.
- [ ] Failing test: ETag changed -> GET, rewrite, `files_changed`, `processed=0`.
- [ ] Failing test: after in-place HTML rewrite the `files` row sha/size match disk; second scan of already-rewritten page does not mark embedded files missing.
- [ ] Failing test: module media unchanged module timestamp + files present -> no HEAD/GET; changed timestamp -> HEAD; ETag mismatch -> GET; file no longer referenced -> missing.
- [ ] Failing test: `_extract_doc` rewrites an existing `.md` when source changed.
- [ ] Implement; green.
- [ ] Commit.

### Task 4: Dropbox attachments + submissions

**Files:**
- Modify: `sync/sync.py` (`_download_assignment_attachments`, `_sync_submission_file`)
- Test: `tests/test_sync_freshness_dropbox.py`

- [ ] Failing test: attachment with same `FileId`+`Size` and local file present -> no download.
- [ ] Failing test: `Size` changed -> re-download, `files_changed`.
- [ ] Failing test: attachment removed from folder list -> its `files` row (from old `attachments_json.local`) gets `missing_since`.
- [ ] Failing test: submission `FileId` same, `Size` differs -> re-download.
- [ ] Implement; green.
- [ ] Commit.

### Task 5: Web indicator

**Files:**
- Modify: `web/src/types.ts`, `web/src/pages/ContentPage.tsx`
- Test: existing web test setup (add a small render/unit test if present).

- [ ] Add `missing_since?: string | null` to `ContentNode`/`FileRecord`.
- [ ] Show a subdued chip "no longer in Brightspace" on tree/file rows with `missing_since`; file remains openable.
- [ ] Run web tests + typecheck/build.
- [ ] Commit.

### Task 6: Full verification

- [ ] `pytest -q` full suite green.
- [ ] `ruff check` (project config) clean on touched files.
- [ ] `npm test` / `tsc` in `web` if configured.
- [ ] Report what changed; no deploy.
