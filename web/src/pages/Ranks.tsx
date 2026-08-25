import { Link, useSearchParams } from 'react-router-dom'
import type { Meta, Ranks as RanksData } from '../api'
import { rankSlug } from '../format'
import { useApi } from '../hooks'
import { Failed, Loading } from '../components/Status'

/**
 * Where the work appeared, per researcher: the CORE rank distribution.
 *
 * Every number is a link into the paper list behind it, because a distribution nobody can
 * open is a distribution nobody can check. `unclassified` is its own column and not folded
 * into `unknown`: a paper no classify run has reached and a paper the table does not list
 * are different facts, and a table that hid the first would overstate the second.
 */
export function Ranks() {
  const [params, setParams] = useSearchParams()
  const group = params.get('group') ?? ''
  const since = params.get('since_year') ?? ''

  const meta = useApi<Meta>('/meta')
  const ranks = useApi<RanksData>('/ranks', {
    group: group || undefined,
    since_year: since || undefined,
  })

  const set = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    value ? next.set(key, value) : next.delete(key)
    setParams(next)
  }

  const papersHref = (rank: string, researcher?: string) => {
    const query = new URLSearchParams({ rank, sort: 'rank' })
    if (researcher) query.set('researcher', researcher)
    else if (group) query.set('group', group)
    if (since) query.set('year_from', since)
    return `/papers?${query}`
  }

  const cell = (count: number, rank: string, researcher?: string) =>
    count > 0 ? <Link to={papersHref(rank, researcher)}>{count}</Link> : <span className="zero">0</span>

  return (
    <section>
      <h1>CORE ranks</h1>
      <p className="lede">
        The tier CORE gives the venue each paper appeared in. Ranks are read off a local table, never from a model, and
        every one of them names the entry it came from.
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
          From year
          <input type="number" placeholder="all years" value={since} onChange={(event) => set('since_year', event.target.value)} />
        </label>
      </div>

      {ranks.loading && <Loading />}
      {ranks.error && <Failed message={ranks.error} />}
      {ranks.data && (
        <>
          <p className="lede">
            {ranks.data.classified} of {ranks.data.totals.papers} papers classified
            {ranks.data.unclassified > 0 && `, ${ranks.data.unclassified} not yet looked up`}
            {ranks.data.taxonomy_versions.length > 0 && ` · table ${ranks.data.taxonomy_versions.join(', ')}`}.
          </p>
          {ranks.data.taxonomy_versions.length > 1 && (
            <p className="warn">
              These ranks were made against more than one edition of the table. The maintainer re-derives them with{' '}
              <code>tracker ranks --recheck</code>.
            </p>
          )}

          {ranks.data.ranks.length === 0 ? (
            <p className="empty">Nothing is classified yet.</p>
          ) : (
            <table className="grid">
              <thead>
                <tr>
                  <th>Researcher</th>
                  <th className="num">Papers</th>
                  {ranks.data.ranks.map((rank) => (
                    <th key={rank} className={`num rank-${rankSlug(rank)}`}>
                      {rank}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {ranks.data.rows.map((row) => (
                  <tr key={row.researcher_id}>
                    <td>
                      <Link to={`/people/${encodeURIComponent(row.researcher_id)}`}>{row.display_name}</Link>
                    </td>
                    <td className="num">{row.papers}</td>
                    {ranks.data!.ranks.map((rank) => (
                      <td key={rank} className="num">
                        {cell(row.per_rank[rank] ?? 0, rank, row.researcher_id)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <th>total</th>
                  <th className="num">{ranks.data.totals.papers}</th>
                  {ranks.data.ranks.map((rank) => (
                    <th key={rank} className="num">
                      {cell(ranks.data!.totals.per_rank[rank] ?? 0, rank)}
                    </th>
                  ))}
                </tr>
              </tfoot>
            </table>
          )}
          <p className="lede">
            A paper two tracked people wrote appears in both their rows and once in the total.
          </p>
        </>
      )}
    </section>
  )
}
