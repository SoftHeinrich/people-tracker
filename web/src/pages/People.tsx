import { Link, useSearchParams } from 'react-router-dom'
import type { Meta, Researcher } from '../api'
import { staleness } from '../format'
import { useApi } from '../hooks'
import { Failed, Loading } from '../components/Status'

/** The index: who is tracked, in which cohort, and how current each record is. */
export function People() {
  const [params, setParams] = useSearchParams()
  const group = params.get('group') ?? ''
  const meta = useApi<Meta>('/meta')
  const people = useApi<Researcher[]>('/researchers', { group: group || undefined })

  return (
    <section>
      <h1>Tracked researchers</h1>
      {meta.data && (
        <p className="lede">
          {meta.data.researchers} researchers, {meta.data.papers} papers, from {meta.data.sources.length} sources.
        </p>
      )}

      <div className="filters">
        <label>
          Group
          <select
            value={group}
            onChange={(event) => {
              const next = new URLSearchParams(params)
              event.target.value ? next.set('group', event.target.value) : next.delete('group')
              setParams(next)
            }}
          >
            <option value="">everyone</option>
            {(meta.data?.groups ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        {group && <Link to={`/coverage?group=${encodeURIComponent(group)}`}>coverage for this group →</Link>}
      </div>

      {people.loading && <Loading />}
      {people.error && <Failed message={people.error} />}
      <table className="grid">
        <thead>
          <tr>
            <th>Name</th>
            <th>Affiliation</th>
            <th>Groups</th>
            <th className="num">Papers</th>
            <th>Record</th>
          </tr>
        </thead>
        <tbody>
          {(people.data ?? []).map((person) => (
            <tr key={person.researcher_id}>
              <td>
                <Link to={`/people/${encodeURIComponent(person.researcher_id)}`}>{person.display_name}</Link>
              </td>
              <td>{person.affiliation ?? '—'}</td>
              <td>{person.groups.join(', ') || '—'}</td>
              <td className="num">{person.paper_count}</td>
              <td className={person.last_pull_at ? '' : 'warn'}>{staleness(person.last_pull_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  )
}
