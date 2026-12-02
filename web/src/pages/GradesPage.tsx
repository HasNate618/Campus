import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { GraduationCap } from 'lucide-react'
import { api } from '@/api/client'
import { useKeyNav, useListCursor, useZoneKeys } from '@/lib/keynav'
import { courseColor } from '@/lib/courses'
import type { CourseGrades, GradeRow, GradesOverview } from '@/types'

/** One decimal, and an em dash when nothing is graded yet. */
function pctText(pct: number | null | undefined): string {
  return pct === null || pct === undefined ? '—' : `${pct.toFixed(1)}%`
}

/** D2L hands back 33.333333333 for a third of a category. Show 33.3. */
function weightText(w: number | null): string {
  return w === null ? '—' : `${Number(w.toFixed(1))}%`
}

/** Two decimals at most: D2L sends 98.3333333333 for an evenly split category. */
function trim2(n: number): string {
  return String(Math.round(n * 100) / 100)
}

function pointsText(row: GradeRow): string {
  if (row.points_numerator === null || row.points_denominator === null) return '—'
  return `${trim2(row.points_numerator)} / ${trim2(row.points_denominator)}`
}

/**
 * The headline number for a course.
 *
 * A released final grade is the LMS's own answer and is shown verbatim, with no
 * "%" of our own invention. Everything else is a local "as of now" estimate and
 * says so — mid-semester there is no single true number, and an unlabelled 92.4
 * reads as a fact.
 */
function standing(c: CourseGrades): { value: string; note: string } {
  // The LMS writes "91.5 %" — a space that is invisible in a table cell and
  // reads as a gap inside the number at 46px. Collapsing it is typography, not
  // arithmetic: the digits and the "%" are still exactly what D2L sent.
  const released = c.final?.displayed_grade?.replace(/\s+%$/, '%')
  if (released) {
    const num = c.final?.points_numerator
    const den = c.final?.points_denominator
    const points = num != null && den != null ? ` · ${num} / ${den}` : ''
    return { value: released, note: `final grade${points}` }
  }
  // Nothing graded: a dash is not an estimate, so the note carries the reason
  // instead of qualifying a number that does not exist.
  if (c.pct === null) {
    return { value: '—', note: c.coverage_note ?? 'nothing graded yet' }
  }
  return {
    value: pctText(c.pct),
    // "estimate" alone is honest but thin; the coverage note is the number's
    // own caveat ("45% of the gradebook weight is in"), so they share a line.
    note: c.coverage_note ? `estimate · ${c.coverage_note}` : 'estimate',
  }
}

function ItemRow({ row }: { row: GradeRow }) {
  const graded = row.points_numerator !== null
  return (
    <div
      className={
        'grade-item' +
        (row.counted ? '' : ' muted') +
        (row.is_nested ? ' nested' : '') +
        (row.is_category ? ' is-category' : '')
      }
    >
      <div className="grade-item-name">
        {row.name}
        {/* "not graded" is already a dash in two columns; only a label that
            adds information ("collection total", "bonus") earns a word here */}
        {row.reason && graded && row.reason !== 'final grade' && (
          <span className="grade-item-reason">{row.reason}</span>
        )}
      </div>
      <span
        className="grade-item-weight"
        title={row.is_nested && row.category ? `share of ${row.category}` : undefined}
      >
        {weightText(row.weight)}
      </span>
      <span className="grade-item-points">{pointsText(row)}</span>
      <span className="grade-item-pct">{graded ? pctText(row.pct) : '—'}</span>
    </div>
  )
}

function CourseDetail({ course }: { course: CourseGrades }) {
  const head = standing(course)
  // No gradebook at all is a different state from "nothing graded yet": there
  // is no number to stand behind, so the block is not drawn at all.
  const synced = course.rows.length > 0
  return (
    <section className="grades-detail" aria-label={`${course.code} grades`}>
      <header className="grades-detail-head">
        <h2>{course.code}</h2>
        <p className="grades-detail-name">{course.name}</p>
        {synced && (
          <div className="grades-standing">
            <span
              className={`grades-standing-value${head.value === '—' ? ' empty' : ''}`}
            >
              {head.value}
            </span>
            <span className="grades-standing-note">{head.note}</span>
          </div>
        )}
      </header>

      {!synced ? (
        <div className="empty compact">No gradebook synced for this course.</div>
      ) : (
        <div className="grades-table">
          <div className="grades-table-head">
            <span>Item</span>
            <span>Weight</span>
            <span>Score</span>
            <span>%</span>
          </div>
          {/* The final-grade row is the headline restated — its points are in
              the line under the number, so it is not a table row. */}
          {course.rows
            .filter((row) => row.grade_type !== 'finalgrade')
            .map((row) => (
              <ItemRow key={row.brightspace_grade_object_id} row={row} />
            ))}
        </div>
      )}
    </section>
  )
}

export function GradesPage() {
  const [params, setParams] = useSearchParams()
  const deepLink = params.get('course')
  const [data, setData] = useState<GradesOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const railRef = useRef<HTMLElement | null>(null)

  const load = useCallback(() => {
    setLoading(true)
    api
      .grades()
      .then((d) => {
        setData(d)
        setError(null)
      })
      .catch((e) => setError(String(e)))
      .finally(() => setLoading(false))
  }, [])

  useEffect(load, [load])

  const courses = data?.courses ?? []

  // Selection lives in the URL: ?course= is what the agent replies and the
  // assignment-detail chip point at.
  const selectedId = useMemo(() => {
    const wanted = Number(deepLink)
    if (courses.some((c) => c.course_id === wanted)) return wanted
    // Open on the first course that actually has a gradebook: the rail mirrors
    // the sidebar, so the first row can be a course with nothing synced yet.
    return (
      courses.find((c) => c.rows.some((r) => r.points_numerator !== null))
        ?.course_id ??
      courses[0]?.course_id ??
      null
    )
  }, [deepLink, courses])

  const selected = courses.find((c) => c.course_id === selectedId) ?? null

  // On a narrow screen the rail is a sideways-scrolling strip, so the selected
  // course can be off screen — deep links and arrow keys must bring it into
  // view or the page looks like it ignored the click.
  useEffect(() => {
    if (!selectedId) return
    railRef.current
      ?.querySelector<HTMLElement>(`[data-course="${selectedId}"]`)
      ?.scrollIntoView({ block: 'nearest', inline: 'center' })
  }, [selectedId])

  const select = useCallback(
    (id: number) => {
      setParams((p) => {
        const next = new URLSearchParams(p)
        next.set('course', String(id))
        return next
      }, { replace: true })
    },
    [setParams],
  )

  // Keyboard: this page owns the course list, so j/k walk the rail instead of
  // the sidebar's — the cursor and the selection are one thing, because the
  // point of walking the list is watching the detail pane change. `h` hands
  // the keys back to the sidebar, matching the course pane's "h = back".
  const cursor = useListCursor(courses.length)

  const step = useCallback(
    (delta: number) => {
      const n = courses.length
      if (n === 0) return
      const from = cursor.cursor
      const next =
        from < 0 ? (delta > 0 ? 0 : n - 1) : Math.max(0, Math.min(n - 1, from + delta))
      cursor.setCursor(next)
      select(courses[next].course_id)
    },
    [courses, cursor, select],
  )

  const { setZone } = useKeyNav()

  useZoneKeys('course', (key) => {
    switch (key) {
      case 'j':
      case 'ArrowDown':
        step(1)
        return courses.length > 0
      case 'k':
      case 'ArrowUp':
        step(-1)
        return courses.length > 0
      case 'g':
      case 'Home':
        cursor.toTop()
        if (courses[0]) select(courses[0].course_id)
        return courses.length > 0
      case 'G':
      case 'End':
        cursor.toBottom()
        if (courses.length) select(courses[courses.length - 1].course_id)
        return courses.length > 0
      case 'h':
        setZone('sidebar')
        return true
      default:
        return false
    }
  })

  // A click, a deep link or an agent reply moves the selection; the cursor
  // follows so j/k continues from where the user is looking.
  useEffect(() => {
    const i = courses.findIndex((c) => c.course_id === selectedId)
    if (i >= 0 && i !== cursor.cursor) cursor.setCursor(i)
  }, [selectedId, courses, cursor])

  return (
    <div className="page page-grades">
      <div className="page-head grades-head">
        <h1 className="page-title">My Grades</h1>
      </div>

      {error && <div className="empty">Couldn't load your grades — {error}</div>}
      {!error && loading && !data && <div className="empty">Loading grades…</div>}
      {!error && !loading && courses.length === 0 && (
        <div className="empty">
          <GraduationCap size={16} /> No gradebook synced yet. Run a sync to pull
          your scores from Brightspace.
        </div>
      )}

      {!error && courses.length > 0 && (
        <div className="grades-split">
          <nav className="grades-rail" aria-label="Courses" ref={railRef}>
            {courses.map((c, i) => {
              const head = standing(c)
              const color = courseColor({ id: c.course_id, color: c.color })
              const isSelected = c.course_id === selectedId
              return (
                <button
                  key={c.course_id}
                  type="button"
                  className={
                    'grades-rail-row' +
                    (isSelected ? ' selected' : '') +
                    (cursor.cursor === i ? ' kbd-cursor' : '')
                  }
                  ref={cursor.setRef(i)}
                  data-course={c.course_id}
                  aria-current={isSelected ? 'true' : undefined}
                  style={{
                    borderLeft: `3px solid ${color}`,
                    background: `linear-gradient(135deg, ${color}${isSelected ? '2e' : '14'} 0%, transparent ${isSelected ? '75%' : '65%'})`,
                  }}
                  onClick={() => select(c.course_id)}
                >
                  <span className="grades-rail-code">{c.code}</span>
                  <span className="grades-rail-standing">{head.value}</span>
                </button>
              )
            })}
          </nav>

          {selected ? (
            <CourseDetail course={selected} />
          ) : (
            <section className="grades-detail">
              <div className="empty compact">
                <GraduationCap size={16} /> Pick a course to see its gradebook.
              </div>
            </section>
          )}
        </div>
      )}

    </div>
  )
}
