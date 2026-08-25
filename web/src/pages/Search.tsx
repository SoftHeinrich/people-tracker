import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import type { Meta, PaperPage, Ranks } from '../api'
import { exportUrl } from '../api'
import { useApi } from '../hooks'
import { PaperList } from '../components/PaperList'
import { Failed, Loading } from '../components/Status'

const PAGE = 25

/** Search across the whole store. The filters live in the URL, so a result is linkable. */
export function Search() {
  const [params, setParams] = useSearchParams()
  const [draft, setDraft] = useState(params.get('q') ?? '')
  const meta = useApi<Meta>('/meta')
  // The ranks actually present, so the filter never offers a tier that matches nothing.
  const ranks = useApi<Ranks>('/ranks')

  // The text box is debounced; the selects apply at once, because a click is a decision.
  useEffect(() => {
    const timer = setTimeout(() => {
      const next = new URLSearchParams(params)
      draft ? next.set('q', draft) : next.delete('q')
      next.delete('offset')
      if (next.toString() !== params.toString()) setParams(next, { replace: true })
    }, 250)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft])

  const query = {
    q: params.get('q') ?? undefined,
    group: params.get('group') ?? undefined,
    researcher: params.get('researcher') ?? undefined,
    source: params.get('source') ?? undefined,
    work_type: params.get('work_type') ?? undefined,
    rank: params.get('rank') ?? undefined,
    year_from: params.get('year_from') ?? undefined,
    year_to: params.get('year_to') ?? undefined,
    sort: params.get('sort') ?? 'date',
  }
  const offset = Number(params.get('offset') ?? 0)
  const page = useApi<PaperPage>('/papers', { ...query, limit: PAGE, offset })

  const set = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    value ? next.set(key, value) : next.delete(key)
    next.delete('offset')
    setParams(next)
  }

  return (
    <section>
      <h1>Papers</h1>

      <div className="filters">
        <input
          type="search"
          placeholder="title, author, venue or DOI"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
        />
        <label>
          Group
          <select value={query.group ?? ''} onChange={(event) => set('group', event.target.value)}>
            <option value="">all</option>
            {(meta.data?.groups ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Source
          <select value={query.source ?? ''} onChange={(event) => set('source', event.target.value)}>
            <option value="">any</option>
            {(meta.data?.sources ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          From
          <input
            type="number"
            value={query.year_from ?? ''}
            placeholder="1990"
            onChange={(event) => set('year_from', event.target.value)}
          />
        </label>
        <label>
          To
          <input
            type="number"
            value={query.year_to ?? ''}
            placeholder="2026"
            onChange={(event) => set('year_to', event.target.value)}
          />
        </label>
        <label>
          CORE rank
          <select value={query.rank ?? ''} onChange={(event) => set('rank', event.target.value)}>
            <option value="">any</option>
            {(ranks.data?.ranks ?? []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Sort
          <select value={query.sort} onChange={(event) => set('sort', event.target.value)}>
            <option value="date">newest first</option>
            <option value="citations">most cited</option>
            <option value="rank">best CORE rank</option>
            <option value="first_seen">recently added</option>
            <option value="title">title</option>
          </select>
        </label>
        <a href={exportUrl('csv', query)}>CSV</a>
        <a href={exportUrl('bib', query)}>BibTeX</a>
      </div>

      {page.loading && <Loading />}
      {page.error && <Failed message={page.error} />}
      {page.data && (
        <>
          <p className="lede">{page.data.total} papers match.</p>
          <PaperList papers={page.data.papers} />
          <div className="pager">
            <button
              disabled={offset === 0}
              onClick={() => {
                const next = new URLSearchParams(params)
                next.set('offset', String(Math.max(0, offset - PAGE)))
                setParams(next)
              }}
            >
              ← previous
            </button>
            <span>
              {Math.min(offset + 1, page.data.total)}–{Math.min(offset + PAGE, page.data.total)} of {page.data.total}
            </span>
            <button
              disabled={offset + PAGE >= page.data.total}
              onClick={() => {
                const next = new URLSearchParams(params)
                next.set('offset', String(offset + PAGE))
                setParams(next)
              }}
            >
              next →
            </button>
          </div>
        </>
      )}
    </section>
  )
}
