# Grades integration — design

**Date:** 2026-12-02
**Status:** implemented 2026-12-02 (ee9a192 → 02d4b47). Verified against the live gradebook; see Evidence.
**Scope:** new `sync/grades.py` + `sync_grades()` sync step, two new tables, one new column, one API route, one agent tool, one **global** web page (not a course tab). No code changed in this doc.

## Problem

Campus knows every deadline but not a single score. `assignments.points` is only `Assessment.ScoreDenominator` (the maximum), and `docs/DATA_MODEL.md:30` states the position explicitly: *"No grade calculator — `weight` is informational only."*

So the app can say "Assignment 3 is due Friday and is worth 10%" but not "you have 92.4% in SE 3309A", which is the question a student actually asks in week 10.

The tempting shortcut is to let the memory miner find the weights, since it already extracts them (`sync/mine.py` → `assignment_updates[].weight`). Measured against the live deployment, that data is not fit for arithmetic:

| Course | `assignments.weight` as mined |
| --- | --- |
| SE 3309A | `0.05, 0.1, 0.1, 0.1, 0.1, 0.0` — unit dropped, sums to 45 |
| ECE 4436A | `0.1` **and** `10.0` in the same column |
| SE 3351A | 23 assignments, all NULL |
| ECE 4436A | `Assignment 4 due` carries `weight=10.0` — a day-of-month, not a weight |

Prose extraction has no unit system, no category structure, and no way to see that `Assignment 2` and `Assignment 2 — Relational Model / Normalization` are one deliverable. It stays useful for the calendar and digests. It never enters the grade math.

## Evidence (measured 2026-12-02, live deployment, six active courses)

Read-only probe of `grades/`, `grades/values/myGradeValues/`, `grades/categories/` and `grades/final/values/myGradeValue` on Western's instance (`le` 1.100):

| Course | values | with `Weighted*` | items | weights present |
| --- | --- | --- | --- | --- |
| ECE 4436A | 4 | 3 | 7 | yes (category + item) |
| SE 3309A | 4 | 4 | 5 | yes (flat) |
| SE 3310A | 5 | 5 | 7 | yes (flat + 1 category) |
| SE 3316A | 1 | 1 | 1 | yes |
| SE 3351A | 7 | **0** | 18 | yes (all `10.0`) |
| SE 3352A | 6 | **0** | 11 | yes (all `10.0`) |

Two findings control the design:

1. **`WeightedNumerator`/`WeightedDenominator` are populated for four courses and null for two.** The null case is not "ungraded" — SE 3351A has 7 real scores (`368.5/368.5`, `85/100`). So the sum-of-weighted path needs a documented fallback, and it is not optional.
2. **`ReleasedDate` is null on 100% of value rows and on the one final grade object that exists.** It is not a visibility signal. `PointsNumerator != null` is.

## What Brightspace gives us

| Endpoint | Holds | Notes from the probe |
| --- | --- | --- |
| `grades/values/myGradeValues/` | one row per valued grade object: `Points*`, `Weighted*`, `DisplayedGrade`, `Comments` | the score source |
| `grades/` | catalog: `Id`, `Name`, `Weight`, `CategoryId`, `MaxPoints`, `GradeType`, `IsBonus`, `IsHidden`, `ExcludeFromFinalGradeCalculation` | includes category objects |
| `grades/categories/` | categories with their `Grades` children inline | redundant with `CategoryId`, useful for names |
| `dropbox/folders/` | `GradeItemId` per folder | **exact** assignment ↔ grade item link, no title matching |
| `grades/final/values/myGradeValue` | final grade object | 404 when the course has none configured |

`GradeType` is a **string** on items (`"Numeric"`) and a **number** on value rows (`1`). Both appear in the same course. Parsers must accept both: `1` Numeric, `9` Category, `4` Text (non-computable).

## Decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Source of weights | D2L gradebook only | It is what the instructor configured and what D2L itself divides by. Measured exact against D2L's own final grade. |
| AI-extracted weights | Display/digest only, never arithmetic | Unit ambiguity and duplicate rows make it unfit (see table above) |
| Primary number | Released final grade verbatim when present | No local math to get wrong |
| Otherwise | "As of now" standing from top-level graded objects | Labelled as an estimate, never presented as the final grade |
| `assignments.status` | untouched | It holds user/agent state; `sync/db.py:280` documents the bug that caused when sync wrote it |
| Derived values in DB | none | one pure `compute_standing()` used by API, agent and digest — no stale copies |
| Category nesting | sum top-level only | summing everything double-counts (measured: 93.69 vs the true 91.5) |
| Placement | global `Grades` page in the sidebar, beside Schedule | "how am I doing" is a cross-course comparison; a per-course tab answers it six times and shows no comparison. Course tab strip is already content/assignments/workspace, global nav has only Home and Schedule |
| In-course entry | grade chip on assignment detail, not a tab | keeps the "looking at this assignment, what did I get" loop in place at the cost of one chip |

## Standing math (validated)

D2L nests: an item inside a category reports its **within-category** share and an unscaled `Weighted*`, while the category object itself carries the course-level contribution. ECE 4436A, verbatim:

```
Assignment 01   itemId 379343  CategoryId 379346  Weight 33.333  Weighted  95.0/100.0   ← nested, skip
Assignments     id     379346  CategoryId None     GradeType 9    Weighted  28.5/ 30.0   ← category, count
Midterm Exam    itemId 379349  CategoryId 0        Weight 30.0    Weighted  26.4/ 30.0   ← top-level, count
Lecture slides  itemId 381242  CategoryId 0        GradeType 4    no value
```

```
standing = Σ WeightedNumerator / Σ WeightedDenominator   over top-level graded objects
         = (28.5 + 26.4) / (30.0 + 30.0)
         = 54.9 / 60.0 = 91.5%
```

D2L's own final grade object for that course: `54.9/60.0`, `DisplayedGrade "91.5 %"`. **Exact match.** Summing all three valued rows instead gives 93.69% — a 2.2-point error, which is what an unvalidated implementation would have shipped.

Top-level means: `CategoryId` is `0`/`None`, **or** the object is itself a category (`GradeType` 9).

Fallback when `Weighted*` are null (SE 3351A, SE 3352A): same top-level set, weight by `Weight`:

```
standing = Σ (Weight * points/max) / Σ Weight        over graded
```

Cross-check on SE 3352A: equal weights → plain mean of `100, 100, 85.7, 90.9, 73.3, 96.7` = **91.10%**. Matches the arithmetic.

Also excluded from standing: `IsBonus`, `ExcludeFromFinalGradeCalculation`, non-numeric `GradeType`, and anything with a null `PointsNumerator`. Shown, flagged, not summed. `CanExceedMaxPoints` may yield >100%.

### Coverage, shown next to the number

```
graded_weight = Σ WeightedDenominator (top-level, graded)
total_weight  = graded_weight + Σ Weight (top-level, ungraded)
```

`SE 3309A: 92.4% — 45 of 55 gradebook weight in` and, when `Σ` top-level weight < 100, the honest note: *"the gradebook accounts for 55 of 100; the rest is not an LMS grade item (usually a final exam)."* That single sentence is what stops `84%` from being read as a fact in week 6.

## Data model

```sql
CREATE TABLE IF NOT EXISTS grade_items (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id                   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    brightspace_grade_object_id INTEGER NOT NULL,
    parent_category_id          INTEGER,          -- NULL/0 = top-level
    name                        TEXT NOT NULL,
    grade_type                  TEXT,             -- numeric|category|text|other (normalized)
    weight                      REAL,             -- within-category share, or course weight
    max_points                  REAL,
    is_bonus                    INTEGER NOT NULL DEFAULT 0,
    exclude_from_final          INTEGER NOT NULL DEFAULT 0,
    is_hidden                   INTEGER NOT NULL DEFAULT 0,
    synced_at                   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(course_id, brightspace_grade_object_id)
);

CREATE TABLE IF NOT EXISTS grade_values (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    grade_item_id       INTEGER NOT NULL REFERENCES grade_items(id) ON DELETE CASCADE,
    points_numerator    REAL,
    points_denominator  REAL,
    weighted_numerator  REAL,
    weighted_denominator REAL,
    displayed_grade     TEXT,
    comments            TEXT,
    last_modified       TEXT,                     -- LMS timestamp, drives change detection
    UNIQUE(grade_item_id)
);
```

Two tables, not one: items are the stable catalog (SE 3351A has 18 items, 7 valued), so a separate value row keeps "exists but ungraded" explicit instead of a column that is null for two different reasons.

The final grade is one of these rows, not a third table: D2L returns it as a grade object (`GradeObjectType` 7), so it stores and reads exactly like anything else.

Plus `ALTER TABLE assignments ADD COLUMN brightspace_grade_item_id INTEGER`, stamped in `sync_dropbox` from each folder's `GradeItemId`.

Dropped in comparison to an earlier sketch: `value_json`. `last_modified` covers change detection, and the two tables already hold every field we use.

## Sync

`sync/sync.py`: `sync_grades(course_id, org_unit)` runs after `sync_dropbox`, same tolerance pattern as its neighbours (`except D2LError: return`). Four calls per course, none of them new auth. Cost: 4 requests × 6 courses.

- values → upsert `grade_values` keyed on the item
- items → upsert `grade_items` (`parent_category_id` from `CategoryId`, `None` when 0)
- categories → names only, folded into `grade_items.name` for category rows (already present via the items call; this exists to catch a category with no items)
- final → stored as a `finalgrade` row (it arrives as a grade object of its own, `GradeObjectType` 7), so there is one read path and no LMS call at read time; 404 simply means the course has no final grade configured

Change detection: `grade_values.last_modified` compared to the stored value. A new score is a sync report card ("New grade: 92.5 %", linking to `/grades?course=<id>`), which is the highest-value output of this whole feature and costs one comparison.

## Read path

One pure function, `sync/grades.py:compute_standing(items, values) -> Standing`, returns `{pct, graded_weight, total_weight, coverage_note, top_level: [...]}` and is the *only* place the math lives. API, agent tool and digest all call it.

- `GET /api/grades` → every active course: standing, coverage, final grade or null, item rows. One call for the whole page, since the page shows every course at once.
- `GET /api/courses/{id}/grades` → the same shape for one course, used by the agent tool and the assignment chip
- `harness_get_grades(course)` agent tool → same standing + per-item rows, so "what's my grade in SE 3309A" and "what am I missing that's worth the most" work. Its reply carries the deep link (`/grades?course=200145`) so chat can jump straight to the expanded row.
- system-prompt line, built from live state like every other fact: `SE 3309A 92.4% (45/55 of gradebook weight in)`; absent courses get no line rather than a zero

## Web

**A global page, not a course tab.** Route `/grades` renders directly under `AppShell`, a sibling of `/schedule`, and is added to `NAV` in `Sidebar.tsx:30` between Schedule and the course list. `CourseLayout` is unchanged — the strip stays content/assignments/workspace.

```
┌─ sidebar ────────┬─ My Grades ────────────────────────────────────────────┐
│ ⌂ Home           │ ┌── courses ───┬─ SE 3309A ────────────────────────┐ │
│ ▤ Schedule       │ │ ECE 2277A  — │ Database Management Systems       │ │
│ ▦ Grades      ◄  │ │ SE 3350B   — │                                   │ │
│                  │ │ ECE 4436A 91.5% │ 93.1%  estimate · 45% of the    │ │
│ COURSES          │ │ SE 3309A  93.1% │        gradebook weight is in   │ │
│ · ECE 4436A      │ │ SE 3310A  85.1% │ ITEM        WEIGHT  SCORE   %   │ │
│ · SE 3309A       │ │ SE 3316A  93.5% │ Assignment 1   10%  95/100  95.0│ │
└──────────────────┴─────────────────┴─────────────────────────────────┘
```

- Two panes in one card: the course rail on the left, the selected course's gradebook on the right, joined by a divider that runs the full height. One surface, because two floating cards read as two unrelated pages.
- **The rail is the sidebar's course list**, same rows and same order (`term DESC, code`), including courses with no gradebook — a selector that hides courses the navigation shows is its own small lie. Rendered with the sidebar's own treatment: 3px course-colour edge, faint gradient, 14px normal-weight code. No coloured dots, no term filter.
- Right pane: code, name, one large standing, one quiet line under it (`final grade · 54.9 / 60`, or `estimate · 45% of the gradebook weight is in`), then the table. Numbers left-align with the heading rather than being flung to the right margin.
- Table columns: item, weight, score, %. Categories carry the course weight and their children are indented under them with their within-category share; ungraded, dropped, bonus and category-total rows are dimmed, since they explain the total without moving it. A released final grade is not a table row — it is the heading, so its points live in the line under the number instead of being restated.
- No subtitle, no disclaimer: the qualifier line under the number says whether it is an estimate, and the numbers say what they are.
- **Keyboard:** `/grades` maps to the `course` key zone (`web/src/lib/keynav.tsx:zoneForPath`), so `j`/`k` walk the course rail and move the selection with it, `g`/`G` jump to the ends, and `h` hands the keys back to the sidebar. Without that mapping the keys silently drove the sidebar list sitting beside the page.
- **Deep link:** `?course=<id>` selects that course (the rail highlights it and scrolls it into view on narrow screens). Used by the agent tool's reply and by the assignment chip.
- **No cross-course aggregate.** No "overall 91.2%" — averaging percentages across courses with different weight structures is meaningless, and it is the number a student would most want to believe.
- Assignment detail keeps a chip: `37 / 40 · 92.5%`, linked through `brightspace_grade_item_id` to `/grades?course=<id>`.

Navigating to `/grades` does not evict a live course tab: `TAB_CAP = 3` (`web/src/lib/courseTabs.ts`) only counts course routes, so hidden tabs stay mounted and switching back is instant.

## Testing

- six fixtures built from the real payloads above (course codes and names replaced), asserting `compute_standing` reproduces each measured number, including **ECE 4436A = 91.5** exactly
- the negative test that matters: summing all valued rows must *not* be the implementation — ECE fixture asserts 91.5, so a regression to 93.69 fails CI
- SE 3352A fixture exercises the null-`Weighted*` fallback (91.10)
- `GradeType` string and int in one payload parses
- text/bonus/excluded items are listed and not summed
- upsert idempotency: two runs, one row per grade object
- `sync_dropbox` stamps `brightspace_grade_item_id` from a real folder fixture
- web: a course with no final grade shows the estimate chip; expanded rows are reachable by keyboard; `?course=<id>` opens that row expanded; the page renders no cross-course average
- web: `/grades` appears in the sidebar without adding a tab to the course strip

## Risks

- **Category detection is load-bearing.** If an instructor creates a category object but leaves items uncategorized, the top-level set is the items themselves and the math still works; if Western changes nesting semantics, the ECE fixture catches it. The failure is loud, not silent.
- **"Treat ungraded as 0".** Some courses configure that. We show graded-only normalized instead, which is the useful number, but it differs from the LMS display. The coverage sentence is the mitigation; the label must stay.
- **Weights that do not sum to 100** (ECE: 180 raw, 70 top-level) mean a naive coverage percentage lies. Hence `coverage_note` rather than a bare fraction.
- **Hidden items** (`IsHidden`) appear for a student who can compute grades. Show them; they are real scores.
- **Grades never leave the machine.** No model call in the read path — the math is SQL and Python.
- **Discoverability.** Per-course entry now depends on one chip. If the chip proves too quiet, the fix is a link in `CourseHubPage`, not a fourth tab.

## Open questions

- Do we surface a grade the LMS has not "released"? `ReleasedDate` is null on every row we probed, including scores the student can already see in the D2L UI, so gating on it would hide everything. Current answer: show what the API returns, since it returns only what the session may see.
- Letter grades: D2L exposes `GradeSchemeUrl`; do we resolve it, or show percentages only in v1? Percentages only unless asked.
- Does the digest mention a new score? Proposed yes, one line, but it changes `sync/report.py` output and is worth deciding separately.

## Follow-ups (out of scope)

- "What do I need on the final" projection from remaining weighted items.
- Grade trends over time (would need a `grade_history` table; `audit_log` is not the right home).
- AI reconcile for courses whose gradebook has no weights at all — one cached, provenance-stamped pass, gated on normalising to 100 ± 2 and mapping to real grade items. Only worth building if a course shows up that needs it; none of the six do.
- Aligning miner weights to grade items so digests quote the same percentage the gradebook does.
