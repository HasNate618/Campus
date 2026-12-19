export interface Course {
  id: number
  code: string
  name: string
  term: string
  instructor?: string | null
  color?: string | null
  is_pilot?: number
  is_active?: number
  file_count?: number
  assignment_count?: number
  last_sync_at?: string | null
}

export interface Announcement {
  id: number
  course_id: number
  course_code?: string
  title: string
  body?: string | null
  body_html?: string | null
  author?: string | null
  posted_at?: string | null
}

export interface WorkspaceNode {
  name: string
  path: string
  type: 'dir' | 'file'
  writable: boolean
  children?: WorkspaceNode[]
  size?: number
  mtime?: string
  kind?: string
}

export interface WorkspaceTree {
  root: string
  nodes: WorkspaceNode[]
}

export interface Assignment {
  id: number
  course_id: number
  title: string
  description?: string | null
  due_at?: string | null
  weight?: number | null
  status: string
  url?: string | null
  closed?: boolean
  rubrics?: Rubric[]
  category?: string | null
  group_category?: string | null
  group_name?: string | null
  points?: number | null
  /** Score from the LMS gradebook, joined via the dropbox folder's GradeItemId. */
  grade?: AssignmentGrade | null
  attachments?: { FileId: number; FileName: string; Size: number; local?: string }[] | null
  /** What was handed in on this folder (yours, or your group's) plus marking.
   *  Read-only mirror of the LMS dropbox; `error` means the folder forbade the read. */
  submissions?: SubmissionRecord[] | null
  /** Why the last submissions read failed (null/absent = it succeeded). */
  submissions_error?: string | null
  /** When submissions were last read from the LMS (UTC). */
  submissions_synced_at?: string | null
  availability?: { StartDate?: string; EndDate?: string } | null
  notes?: string | null
}

/** One file handed in: `local` is the corpus path once it is downloaded. */
export interface SubmissionFile {
  FileId: number
  FileName: string
  Size?: number | null
  local?: string
  submitted_by?: string
  submitted_at?: string | null
}

export interface SubmissionRecord {
  /** Set instead of the rest when the LMS refused the read (e.g. "no access"). */
  error?: string
  entity?: string
  entity_kind?: string
  status?: number
  status_label?: string
  score?: number | null
  completed_at?: string | null
  submitted_at?: string | null
  files?: SubmissionFile[]
  feedback_files?: SubmissionFile[]
  feedback_text?: string | null
  rubric?: unknown[]
  /** True when the record comes from files on disk, not a live LMS read. */
  derived?: boolean
}

export interface AssignmentGrade {
  earned: number | null
  out_of: number | null
  pct: number | null
  displayed_grade?: string | null
  comments?: string | null
}

/** One gradebook row. `counted` is false for nested items, bonuses and
 *  ungraded work — they still display, they just do not move the number. */
export interface GradeRow {
  brightspace_grade_object_id: number
  name: string
  grade_type: string
  category: string | null
  weight: number | null
  max_points: number | null
  points_numerator: number | null
  points_denominator: number | null
  weighted_numerator: number | null
  weighted_denominator: number | null
  pct: number | null
  displayed_grade: string | null
  comments: string | null
  last_modified: string | null
  is_bonus: boolean
  excluded_from_final: boolean
  is_hidden: boolean
  is_category: boolean
  is_nested: boolean
  counted: boolean
  reason: string | null
}

export interface CourseGrades {
  course_id: number
  code: string
  name: string
  term: string
  color?: string | null
  pct: number | null
  method: string | null
  graded_weight: number
  total_weight: number
  coverage: number | null
  coverage_note: string
  final: {
    displayed_grade: string | null
    points_numerator: number | null
    points_denominator: number | null
    weighted_numerator: number | null
    weighted_denominator: number | null
  } | null
  rows: GradeRow[]
}

export interface GradesOverview {
  courses: CourseGrades[]
}

export interface RubricLevel {
  Id: number
  Name: string
  Points?: number
}

export interface RubricCell {
  Feedback?: { Text?: string; Html?: string }
  Description?: { Text?: string; Html?: string }
}

export interface RubricCriterion {
  Id: number
  Name: string
  Cells?: RubricCell[]
}

export interface RubricGroup {
  Name?: string
  Levels?: RubricLevel[]
  Criteria?: RubricCriterion[]
}

export interface Rubric {
  RubricId: number
  Name: string
  ScoringMethod?: number
  CriteriaGroups?: RubricGroup[]
}

export interface ContentNode {
  id: number
  course_id: number
  parent_id: number | null
  node_type: 'module' | 'topic'
  topic_type?: string | null
  title: string
  /** Modules carry Brightspace landing-page HTML; link topics carry the external URL. */
  description?: string | null
  url?: string | null
  sort_order: number
  is_hidden?: number
  is_locked?: number
  /** Set by sync when Brightspace no longer lists this node. */
  missing_since?: string | null
}

export type FileFormat = 'markdown' | 'html' | 'code' | 'pdf' | 'download'

export interface FileContent {
  content: string
  format: FileFormat
  rawUrl: string | null
}

export interface FileRecord {
  id: number
  course_id: number
  content_node_id?: number | null
  path: string
  kind: string
  processed: number
  /** Set by sync when Brightspace no longer lists this file. */
  missing_since?: string | null
}

export interface Event {
  id: number
  course_id?: number | null
  course_code?: string
  kind: string
  title: string
  starts_at: string
  ends_at?: string | null
  notes?: string | null
}

export interface SyncRun {
  id: number
  started_at: string
  finished_at?: string | null
  status: string
  trigger: string
  courses_processed: number
  files_new: number
  files_changed: number
  announcements_new: number
  facts_added: number
  log_path?: string | null
  error?: string | null
}

export interface CourseHub {
  course: Course
  announcements: Announcement[]
  events: Event[]
  assignments_upcoming: Assignment[]
  memory_facts: { id: number; fact: string; category: string }[]
  recent_files: FileRecord[]
  stats: { file_count: number; assignment_count: number; processed_files: number }
}

export interface ChatMessage {
  role: 'user' | 'assistant' | 'tool'
  content: string
  tool?: string
  toolResult?: string
}

/** What the user has open in the app, sent with a turn so "explain this"
 *  resolves to something concrete.
 *
 *  Identity and position only — the server looks the path, title and deadline
 *  up from the database, so a stale field here cannot invent them, and an id
 *  that no longer exists simply produces no context.
 */
export type ViewContext =
  | {
      kind: 'content'
      courseId: number
      fileId: number
      page: number | null
      pageCount: number | null
    }
  | {
      kind: 'assignment'
      courseId: number
      assignmentId: number
    }

// ── schedule (GET /api/courses/schedule) ───────────────────────────────
export interface Meeting {
  day: 'M' | 'Tu' | 'W' | 'Th' | 'F'
  start: string
  end: string
  room?: string
}

export interface ScheduleBlock {
  type: 'LEC' | 'LAB' | 'TUT'
  section: string
  crn: number
  instructor?: string
  meetings: Meeting[]
}

export interface ScheduleCourse {
  id: number
  code: string
  name: string
  credit?: string
  mode: string
  blocks: ScheduleBlock[]
}

export const DAY_FULL: Record<Meeting['day'], string> = {
  M: 'Monday',
  Tu: 'Tuesday',
  W: 'Wednesday',
  Th: 'Thursday',
  F: 'Friday',
}
