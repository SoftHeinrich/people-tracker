import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import type { Brief, Researcher } from '../api'
import { exportUrl } from '../api'
import { formatDate, staleness } from '../format'
import { useApi } from '../hooks'
import { Breakdown } from '../components/Breakdown'
import { PaperList } from '../components/PaperList'
import { Failed, Loading } from '../components/Status'

const PAGE = 25

/**
 * One person, one period. The window is on publication date — what came out in 2025 —
 * which is a different question from what this tool first saw in 2025, and the answer
 * carries when the record was last pulled so an empty year cannot be mistaken for a
 * broken one.
 */
export function Person() {
  const { id = '' } = useParams()
  const [year, setYear] = useState<string>('')
  const [offset, setOffset] = useState(0)

  const person = useApi<Researcher>(`/researchers/${encodeURIComponent(id)}`)
  const brief = useApi<Brief>(`/researchers/${encodeURIComponent(id)}/brief`, {
    year: year || undefined,
    limit: PAGE,
    offset,
  })

  if (person.loading) return <Loading />
  if (person.error) return <Failed message={person.error} />
  if (!person.data) return null

  const record = person.data
  const years = Object.keys(brief.data?.breakdowns.by_year ?? {})

  return (
    <section>
      <h1>{record.display_name}</h1>
      <p className="lede">
        {record.affiliation ?? 'no affiliation on file'}
        {record.groups.length > 0 && ` · ${record.groups.join(', ')}`} · {staleness(record.last_pull_at)}
      </p>

      <div className="ids">
        {Object.entries(record.ids).map(([source, value]) => (
          <span key={source} className="tag">
            {source}: {value}
          </span>
        ))}
        {record.missing_ids.map((source) => (
          <span key={source} className="tag missing" title="No id here: the evidence did not confirm one, so it was left empty.">
            {source}: none
          </span>
        ))}
      </div>

      {record.evidence && (
        <details className="evidence">
          <summary>Why this identity was accepted</summary>
          <p>
            {record.evidence.method}, confidence {record.evidence.confidence.toFixed(2)}
            {record.evidence.resolved_at && ` · ${formatDate(record.evidence.resolved_at)}`}
          </p>
          <ul>
            {record.evidence.evidence.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
          {record.evidence.alternatives_rejected.length > 0 && (
            <>
              <p>Rejected alternatives:</p>
              <ul>
                {record.evidence.alternatives_rejected.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </>
          )}
        </details>
      )}

      <div className="filters">
        <label>
          Year
          <select
            value={year}
            onChange={(event) => {
              setYear(event.target.value)
              setOffset(0)
            }}
          >
            <option value="">all years</option>
            {years.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
        <a href={exportUrl('csv', { researcher: id })}>CSV</a>
        <a href={exportUrl('bib', { researcher: id })}>BibTeX</a>
        <Link to={`/papers?researcher=${encodeURIComponent(id)}`}>search these papers →</Link>
        <Link to={`/papers?researcher=${encodeURIComponent(id)}&sort=rank`}>by CORE rank →</Link>
      </div>

      {brief.loading && <Loading />}
      {brief.error && <Failed message={brief.error} />}
      {brief.data && (
        <>
          <p className="lede">
            {brief.data.total} papers{year && ` in ${year}`} of {brief.data.corpus_size} tracked
            {brief.data.newly_seen > 0 && `, ${brief.data.newly_seen} first seen in the window`}.
          </p>

          <div className="breakdowns">
            <Breakdown title="Years" counts={brief.data.breakdowns.by_year} />
            <Breakdown title="Types" counts={brief.data.breakdowns.by_work_type} />
            <Breakdown title="CORE ranks" counts={brief.data.breakdowns.by_core_rank} />
            <Breakdown title="Venues" counts={brief.data.breakdowns.by_venue} />
            <Breakdown title="Sources" counts={brief.data.breakdowns.by_source} />
            <Breakdown title="Coauthors" counts={brief.data.breakdowns.coauthors} />
            <Breakdown title="Collections" counts={brief.data.breakdowns.by_collection} />
          </div>

          <PaperList papers={brief.data.papers} />

          <div className="pager">
            <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
              ← newer
            </button>
            <span>
              {Math.min(offset + 1, brief.data.total)}–{Math.min(offset + PAGE, brief.data.total)} of {brief.data.total}
            </span>
            <button disabled={offset + PAGE >= brief.data.total} onClick={() => setOffset(offset + PAGE)}>
              older →
            </button>
          </div>
        </>
      )}
    </section>
  )
}
