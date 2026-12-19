# Sync freshness and missing-in-LMS marking — design

**Date:** 2026-12-19
**Status:** approved (approach chosen by user: metadata-gated fetch; never delete, flag instead)

## Problem

Campus only picks up new material today. The download paths short-circuit on
"the local file exists" (`_download_topic_file`, `sync_module_media`,
`_download_attachment`) so a file replaced in Brightspace under the same path is
never re-fetched, and nothing notices material the LMS no longer lists. The
`upsert_file` bookkeeping already handles a change correctly once detected
(`changed` flag, `processed=0`, re-extract, re-index), so the gap is detection.

Concrete case: `2026F/SE3316A/content/Notes, Labs and Videos/Slides.html` was
downloaded 2026-09-02, while the topic's `LastModifiedDate` is 2026-12-03 and
the live page lists 12 new Notes-2026 files. Every sync reports `files_changed=0`.

Second bug found while investigating: `sync_embedded` rewrites HTML in place
(enforced URLs → `/api/assets/...`) without updating the `files` row's
`sha256`/`size`, so the row and the disk disagree for those pages.

## Freshness signals (probed against westernu.brightspace.com, LE 1.101)

| Source | Signal | Cost per sync |
| --- | --- | --- |
| Content tree (`/content/root/`, `/content/modules/{id}/structure/`) | `LastModifiedDate` on every module and topic (14/14, 15/15 present) | already fetched by the walk |
| Topic file (`/content/topics/{id}/file`) | none — no ETag, Last-Modified or Content-Length headers | n/a |
| Enforced URL (`/content/enforced/...`) | `ETag`, `Last-Modified`, `Content-Length` (HEAD works, Range supported) | one HEAD per file |
| Dropbox folder attachments | `FileId`, `Size` per attachment (folder has no modified date) | already fetched by `sync_dropbox` |
| Dropbox submission files | `FileId`, `Size` | already fetched |
| Announcements / news | `LastModifiedDate` on each item | already fetched |

`LastModifiedDate` is `null` on some tenants; when it is missing the file is
downloaded and sha-compared (the old always-fetch behaviour), so a null never
hides a change.

## Design

### 1. Store what the LMS said

`schema.sql` + idempotent migrations in `sync/db.py`:

- `content_nodes.lms_modified_at TEXT` — `LastModifiedDate` most recently
  confirmed current. For file topics only written after the file was actually
  fetched/verified, so a failed download retries next run.
- `content_nodes.lms_seen_at TEXT` — last time the node appeared in the LMS tree
  walk. Synthetic module-media nodes never get it; they are pruned by their
  module's own reconciliation instead.
- `content_nodes.media_lms_modified_at TEXT` — the module's `LastModifiedDate`
  when its embedded media were last checked.
- `content_nodes.missing_since TEXT` — set when the node disappears from a
  complete walk; cleared when it comes back.
- `files.missing_since TEXT` — set when the file is no longer in Brightspace.
- `lms_files.etag TEXT`, `lms_files.last_modified TEXT` — HTTP validators for
  enforced-URL files (existing table already records FileId/Size/sha for
  submissions and attachments).

### 2. Gate the fetches

- **Content walk** (`sync_content`): upsert every node with `lms_seen_at` and
  `lms_modified_at`. A file topic is fetched only when its stored
  `lms_modified_at` differs from the incoming value, when no local file exists,
  or when the value is null. Modules and non-file topics store their timestamp
  immediately.
- **Module media** (`sync_module_media`): re-run a module's media check only when
  the module's `LastModifiedDate` differs from `media_lms_modified_at` (or is
  null / not yet stamped). Per file, HEAD the enforced URL and compare
  `ETag`/`Last-Modified` + `Content-Length` against `lms_files`; GET only on a
  mismatch or missing validators.
- **Embedded files in HTML pages** (`sync_embedded`): the HTML page is only
  re-downloaded when its topic timestamp changes (from the walk above). While
  scanning a freshly downloaded raw page, HEAD each enforced URL the same way and
  GET only when changed.
- **Dropbox attachments** (`_download_assignment_attachments`): compare
  `FileId` and `Size` against the `lms_files` record for the local path; fetch
  when missing or different. Record after fetching.
- **Submissions** (`_sync_submission_file`): compare `Size` as well as `FileId`.

### 3. Changed content

Existing path, now actually reached: rewritten bytes, `files.processed=0`,
re-extraction overwrites the `.md`, `search.rebuild` re-embeds by content hash
and prunes refs that vanish. Two fixes so it stays correct:

- `sync_embedded` updates the HTML file's `files` row (`sha256`, `size`) after an
  in-place rewrite, without touching `processed` or emitting a change delta.
- `_extract_doc` no longer skips when the `.md` sibling exists (that made a
  changed `.doc` keep its old text); it rewrites the `.md`.
- Converted office PDFs already regenerate on newer source mtime.

### 4. Missing, never deleted

Nothing is removed from disk, SQLite, or the search index.

- After a **complete** course walk (no module-structure fetch failures during
  this course's walk), nodes with `lms_seen_at` whose Brightspace id is not in
  the seen set get `missing_since = now`; descendants of a missing node (e.g.
  synthetic module-media topics under a removed module) cascade. Nodes seen
  again get `missing_since = NULL`.
- Files inherit: a file is missing when its own `missing_since` is set, or when
  every node it is attached to (`content_node_id`, `file_topics`) is missing.
- `sync_embedded` on a freshly fetched page marks files previously attached to
  that page's node whose link is no longer present; `sync_module_media` does the
  same for a module's `content/Units` files.
- Dropbox attachments that disappear from a folder's list are marked missing on
  the old `attachments_json.local` path.
- API `list_content_nodes`, `list_files` already `SELECT *`, so `missing_since`
  is in the JSON. Web: ContentPage shows a subdued "no longer in Brightspace"
  chip on such rows; the file stays openable.
- No status change to what search/agent tools return: deleted-but-synced
  material stays searchable, just flagged.

## Out of scope

- No deletion of local files or DB rows (explicit user choice).
- No change to grades/syllabus/announcement content handling beyond the
  metadata already re-pulled every run.
- No new HTTP endpoints; no schema-breaking change.
