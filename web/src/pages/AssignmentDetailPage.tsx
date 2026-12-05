import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ArrowLeft, Download, ExternalLink, Paperclip } from 'lucide-react'
import { api } from '@/api/client'
import { useZoneKeys } from '@/lib/keynav'
import { useChat } from '@/chat/ChatContext'
import { sanitizeHtml } from '@/lib/sanitize'
import { fmtDue, isPast } from '@/lib/format'
import type { Assignment, Rubric, RubricCell } from '@/types'

function cellText(c?: RubricCell): string {
  const t = c?.Description?.Text || c?.Feedback?.Text || ''
  return t.replace(/\r?\n/g, ' ').trim()
}

/** Compact D2L rubric grid: levels as columns, criteria as rows. */
function RubricView({ rubrics }: { rubrics: Rubric[] }) {
  return (
    <div className="rubric-view">
      {rubrics.map((rb) => (
        <div key={rb.RubricId} className="rubric">
          <p className="rubric-name">{rb.Name}</p>
          {rb.CriteriaGroups?.map((g, gi) => (
            <table key={gi} className="rubric-table">
              <thead>
                <tr>
                  <th>Criterion</th>
                  {g.Levels?.map((lv) => (
                    <th key={lv.Id}>
                      {lv.Name}
                      {lv.Points != null ? ` · ${lv.Points}` : ''}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {g.Criteria?.map((c) => (
                  <tr key={c.Id}>
                    <td className="rubric-crit">{c.Name}</td>
                    {g.Levels?.map((lv, li) => (
                      <td key={lv.Id}>{cellText(c.Cells?.[li]) || '—'}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
        </div>
      ))}
    </div>
  )
}

function statusChip(a: Assignment): { cls: string; label: string } {
  if (a.status === 'submitted' || a.status === 'graded') return { cls: 'chip green', label: a.status }
  if (a.status === 'extended') return { cls: 'chip amber', label: a.status }
  if (isPast(a.due_at)) return { cls: 'chip red', label: 'overdue' }
  return { cls: 'chip', label: 'open' }
}

export function AssignmentDetailPage() {
  const { courseId, assignmentId } = useParams()
  const cid = Number(courseId)
  const aid = Number(assignmentId)
  const navigate = useNavigate()
  const { publishView } = useChat()
  const [a, setA] = useState<Assignment | null>(null)
  const [loading, setLoading] = useState(true)

  // h exits an opened assignment back to the list.
  useZoneKeys('course', (key) => {
    if (key === 'h') {
      navigate(`/courses/${cid}/assignments`)
      return true
    }
    return false
  })

  useEffect(() => {
    setLoading(true)
    api
      .assignment(cid, aid)
      .then(setA)
      .catch(console.error)
      .finally(() => setLoading(false))
  }, [cid, aid])

  // Announce the open assignment so "explain this" or "what do I need to do"
  // resolves to it. Ids only — the server reads the title, due date and status
  // from the database. Left in place when this page unmounts, because the chat
  // pane may be fullscreen by the time the question is asked.
  useEffect(() => {
    if (!Number.isFinite(cid) || !Number.isFinite(aid)) return
    publishView({ kind: 'assignment', courseId: cid, assignmentId: aid })
  }, [cid, aid, publishView])

  if (loading) return <div className="empty compact">Loading…</div>
  if (!a) return <div className="empty compact">Assignment not found.</div>

  const s = statusChip(a)
  return (
    <div className="card" style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8, flexWrap: 'wrap' }}>
        <Link className="icon-btn" to={`/courses/${cid}/assignments`} title="Back to assignments">
          <ArrowLeft size={14} />
        </Link>
        <h2 className="page-title" style={{ margin: 0, fontSize: 17 }}>
          {a.group_name ? `${a.group_name}: ` : ''}
          {a.title}
        </h2>
        <span className={s.cls}>{s.label}</span>
        {a.grade && (
          <Link
            className="chip green"
            to={`/grades?course=${a.course_id}`}
            title="Your score from the Brightspace gradebook"
          >
            {a.grade.earned} / {a.grade.out_of}
            {a.grade.pct != null ? ` · ${a.grade.pct}%` : ''}
          </Link>
        )}
        <span className="assign-actions">
          {/* The brief itself: most assignments have no attached files, so this
              is the only way to keep the instructions. Rendered server-side as
              Markdown so it opens anywhere. */}
          <a
            className="btn btn-outline btn-sm"
            href={`/api/courses/${cid}/assignments/${aid}/brief`}
            download
            title="Download the assignment brief"
          >
            <Download size={12} /> Brief
          </a>
          {a.url && (
            <a
              className="btn btn-outline btn-sm"
              href={a.url}
              target="_blank"
              rel="noreferrer noopener"
            >
              <ExternalLink size={12} /> Open in Brightspace
            </a>
          )}
        </span>
      </div>
      <div className="assign-meta">
        <span className="kv-key">Due</span>
        <span className="kv-value">{fmtDue(a.due_at)}</span>
        {a.points != null && (
          <>
            <span className="kv-key">Points</span>
            <span className="kv-value">{a.points} pts</span>
          </>
        )}
        {a.category && (
          <>
            <span className="kv-key">Category</span>
            <span className="kv-value">{a.category}</span>
          </>
        )}
        {a.group_category && (
          <>
            <span className="kv-key">Group</span>
            <span className="kv-value">
              {a.group_name ? `${a.group_name} — ` : ''}team submission
            </span>
          </>
        )}
        {a.weight != null && (
          <>
            <span className="kv-key">Weight</span>
            <span className="kv-value">{a.weight}%</span>
          </>
        )}
        {a.availability?.EndDate && (
          <>
            <span className="kv-key">Closes</span>
            <span className="kv-value">{fmtDue(a.availability.EndDate)}</span>
          </>
        )}
      </div>
      {a.attachments?.length ? (
        <>
          <p className="rubric-name">Attachments</p>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12 }}>
            {a.attachments.map((at) =>
              at.local ? (
                // Two affordances on purpose: the chip opens the file (a PDF
                // reads in the browser viewer), the icon SAVES it. Same-origin
                // `download` forces the save; without it a PDF just opens and
                // the reader has to know to use the viewer's own save button.
                <span key={at.FileId} style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                  <a
                    className="chip"
                    href={`/api/assets/${encodeURI(at.local)}`}
                    target="_blank"
                    rel="noreferrer noopener"
                    style={{ textDecoration: 'none', color: 'inherit' }}
                  >
                    <Paperclip size={11} style={{ verticalAlign: -2 }} /> {at.FileName}
                  </a>
                  <a
                    className="icon-btn"
                    href={`/api/assets/${encodeURI(at.local)}`}
                    download={at.FileName}
                    title={`Download ${at.FileName}`}
                    aria-label={`Download ${at.FileName}`}
                  >
                    <Download size={12} />
                  </a>
                </span>
              ) : (
                <span key={at.FileId} className="chip">
                  <Paperclip size={11} style={{ verticalAlign: -2 }} /> {at.FileName}
                </span>
              )
            )}
          </div>
        </>
      ) : null}
      {a.description?.trim() && (
        <>
          <p className="rubric-name">Description</p>
          {/* Brightspace descriptions are HTML (<p>/<strong>Key:</strong>
              structure) — rendering as markdown re-parses the text and
              mangles it (lines after symbols become lists etc.). */}
          <div className="md html" dangerouslySetInnerHTML={{ __html: sanitizeHtml(a.description) }} />
        </>
      )}
      {a.rubrics?.length ? <RubricView rubrics={a.rubrics} /> : null}
    </div>
  )
}
