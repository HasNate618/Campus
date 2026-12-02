import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { GraduationCap } from 'lucide-react'
import { api } from '@/api/client'
import { courseColor } from '@/lib/courses'
import type { CourseGrades, GradeRow, GradesOverview } from '@/types'

/** One decimal, and an em dash when nothing is graded yet. */
function pctText(pct: number | null): string {
  return pct === null || pct === undefined ? '—' : `${pct.toFixed(1)}%`
}

/** D2L hands back 33.333333333 for a third of a category. Show 33.3. */
function weightText(w: number): string {
  return `${Number(w.toFixed(1))}%`
}

function pointsText(row: GradeRow): string {
  if (row.points_numerator === null || row.points_denominator === null) {
    return row.reason === 'not graded' ? 'not graded' : '—'
  }
  return `${row.points_numerator} / ${row.points_denominator}`
}

/**
 * The headline number for a course.
 *
 * A released final grade is the LMS's own answer and is shown verbatim, with no
 * "%" of our own invention. Everything else is a local "as of now" estimate and
 * says so — mid-semester there is no single true number, and an unlabelled 92.4
 * reads as a fact.
 */
function headline(c: CourseGrades): { value: string; estimated: boolean; label: string } {
  const released = c.final?.displayed_grade
  if (released) return { value: released, estimated: false, label: 'final grade' }
  return { value: pctText(c.pct), estimated: true, label: 'as of now' }
}

function CourseRow({ course, open }: { course: CourseGrades; open: boolean }) {
  const head = headline(course)
  const color = courseColor({ id: course.course_id, color: course.color })
  return (
    // `open` is passed only when true: a controlled `open={false}` would slam
    // the row shut again on every render, undoing the user's own toggle.
    <details
      className="grade-course"
      {...(open ? { open: true } : {})}
      id={`course-${course.course_id}`}
    >
      <summary className="grade-summary">
        <span className="grade-dot" style={{ background: color }} aria-hidden />
        <span className="grade-code">{course.code}</span>
        <span className="grade-standing">{head.value}</span>
        <span className="grade-note">
          {head.estimated && (
            <span className="chip amber grade-estimate">estimate</span>
          )}{' '}
          {course.coverage_note}
        </span>
      </summary>
      <div className="grade-items">
        {course.rows.length === 0 && (
          <div className="empty compact">No gradebook synced for this course.</div>
        )}
        {course.rows.map((row) => (
          <div
            className={
              'grade-item' +
              (row.counted ? '' : ' muted') +
              (row.is_nested ? ' nested' : '') +
              (row.is_category ? ' is-category' : '')
            }
            key={row.brightspace_grade_object_id}
          >
            <div className="grade-item-main">
              {/* A nested item already sits under its category, so repeating
                  the category name on every child row was pure noise. */}
              <div className="grade-item-name">{row.name}</div>
              <div className="grade-item-sub">
                {row.weight !== null && (
                  <span>
                    {row.is_nested && row.category
                      ? `${weightText(row.weight)} of ${row.category}`
                      : `weight ${weightText(row.weight)}`}
                  </span>
                )}
                {row.is_category && <span>category total</span>}
                {row.reason && <span>{row.reason}</span>}
                {row.is_hidden && <span>hidden from students</span>}
              </div>
            </div>
            <div className="grade-item-score">
              <span className="grade-item-points">{pointsText(row)}</span>
              <span className="grade-item-pct">{pctText(row.pct)}</span>
            </div>
          </div>
        ))}
      </div>
    </details>
  )
}

export function GradesPage() {
  const [params, setParams] = useSearchParams()
  const deepLink = params.get('course')
  const [term, setTerm] = useState<string | null>(null)
  const [data, setData] = useState<GradesOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    setLoading(true)
    api
      .grades(term)
      .then((d) => {
        setData(d)
        setError(null)
        // First load with no term: adopt the server's default so the toggle
        // and the rows agree instead of showing "all terms" under one button.
        if (!term && d.term) setTerm(d.term)
      })
      .catch((e) => setError(String(e)))
      .finally(() => setLoading(false))
  }, [term])

  useEffect(load, [load])

  // Deep link (?course=ID): open that course and scroll it into view. Used by
  // the agent's reply and the assignment grade chip.
  useEffect(() => {
    if (!deepLink || !data) return
    const el = document.getElementById(`course-${deepLink}`)
    if (el) {
      el.setAttribute('open', '')
      el.scrollIntoView({ block: 'start' })
    }
  }, [deepLink, data])

  const terms = data?.terms ?? []
  const courses = data?.courses ?? []
  const openId = useMemo(
    () => (deepLink ? Number(deepLink) : null),
    [deepLink],
  )

  return (
    <div className="page page-grades">
      <div className="page-head">
        <h1>My Grades</h1>
        <p className="page-sub">
          {courses.length} course{courses.length === 1 ? '' : 's'} · from the
          Brightspace gradebook
        </p>
      </div>

      {terms.length > 1 && (
        <div className="term-toggle">
          {terms.map((t) => (
            <button
              key={t}
              className={`term-btn${t === term ? ' active' : ''}`}
              onClick={() => {
                setTerm(t)
                // the deep link is bound to a course from a term; keep the URL
                // honest rather than pointing at a row that is now hidden
                if (deepLink) setParams({}, { replace: true })
              }}
            >
              {t}
            </button>
          ))}
        </div>
      )}

      {error && <div className="empty">Couldn't load your grades — {error}</div>}
      {!error && loading && !data && <div className="empty">Loading grades…</div>}
      {!error && !loading && courses.length === 0 && (
        <div className="empty">
          <GraduationCap size={16} /> No gradebook synced yet. Run a sync to pull
          your scores from Brightspace.
        </div>
      )}

      <div className="grade-list">
        {courses.map((c) => (
          <CourseRow
            key={c.course_id}
            course={c}
            open={openId === c.course_id}
          />
        ))}
      </div>

      {courses.length > 0 && (
        <p className="grade-foot">
          Grades come from the LMS gradebook. A percentage marked{' '}
          <span className="chip amber grade-estimate">estimate</span> is
          calculated from graded work only, so it is not a final grade.{' '}
          <Link to="/courses">Open a course</Link> to see what is still due.
        </p>
      )}
    </div>
  )
}
