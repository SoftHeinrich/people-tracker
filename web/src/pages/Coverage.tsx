import { useSearchParams } from 'react-router-dom'
import { Link } from 'react-router-dom'
import type { Coverage as CoverageData, Gaps, Meta } from '../api'
import { useApi } from '../hooks'
import { Failed, Loading } from '../components/Status'

/**
 * Which sources hold which paper — the view a group needs when it has to report its
 * output. A paper four global indexes know and the institutional repository does not is
 * a filing gap, and it is invisible from any single source.
 */
export function Coverage() {
  const [params, setParams] = useSearchParams()
  const group = params.get('group') ?? ''
  const missing = params.get('missing') ?? ''

  const meta = useApi<Meta>('/meta')
  const coverage = useApi<CoverageData>('/coverage', { group: group || undefined })
  const gaps = useApi<Gaps>(missing ? '/coverage/gaps' : null, { source: missing, group: group || undefined })

  const set = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    value ? next.set(key, value) : next.delete(key)
    setParams(next)
  }

  return (
    <section>
      <h1>Coverage</h1>
      <p className="lede">
        How many of each researcher’s papers each source holds. Only sources that could plausibly have the paper are
        counted.
      </p>

      <div className="filters">
        <label>
          Group
          <select value={group} onChange={(event) => set('group', event.target.value)}>
            <option value="">everyone</option>
            {(meta.data?.groups ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Missing from
          <select value={missing} onChange={(event) => set('missing', event.target.value)}>
            <option value="">nothing selected</option>
            {(coverage.data?.sources ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
      </div>

      {coverage.loading && <Loading />}
      {coverage.error && <Failed message={coverage.error} />}
      {coverage.data && (
        <table className="grid">
          <thead>
            <tr>
              <th>Researcher</th>
              <th className="num">Papers</th>
              {coverage.data.sources.map((source) => (
                <th key={source} className="num">
                  {source}
                </th>
              ))}
              {coverage.data.collections.map((label) => (
                <th key={label} className="num">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {coverage.data.rows.map((row) => (
              <tr key={row.researcher_id}>
                <td>
                  <Link to={`/people/${encodeURIComponent(row.researcher_id)}`}>{row.display_name}</Link>
                </td>
                <td className="num">{row.papers}</td>
                {coverage.data!.sources.map((source) => (
                  <td key={source} className="num">
                    {row.per_source[source] ?? 0}
                  </td>
                ))}
                {coverage.data!.collections.map((label) => (
                  <td key={label} className="num">
                    {row.per_collection[label] ?? 0}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th>total</th>
              <th className="num">{coverage.data.totals.papers}</th>
              {coverage.data.sources.map((source) => (
                <th key={source} className="num">
                  {coverage.data!.totals.per_source[source] ?? 0}
                </th>
              ))}
              {coverage.data.collections.map((label) => (
                <th key={label} className="num">
                  {coverage.data!.totals.per_collection[label] ?? 0}
                </th>
              ))}
            </tr>
          </tfoot>
        </table>
      )}

      {missing && gaps.loading && <Loading />}
      {missing && gaps.error && <Failed message={gaps.error} />}
      {missing && gaps.data && (
        <>
          <h2>
            {gaps.data.total} papers missing from {gaps.data.source}
          </h2>
          <ol className="papers">
            {gaps.data.papers.map((paper) => (
              <li key={`${paper.researcher_id}-${paper.paper_id}`}>
                <div className="title">{paper.title}</div>
                <div className="meta">
                  {paper.year} · {paper.researcher_id} · {paper.doi ?? 'no DOI'}
                </div>
              </li>
            ))}
          </ol>
        </>
      )}
    </section>
  )
}
