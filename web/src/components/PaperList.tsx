import type { Paper } from '../api'
import { authorLine, paperLink } from '../format'
import { RankBadge } from './RankBadge'

/** One entry per paper, with its provenance: which sources hold this record, and — where
 * a classify run has reached it — the CORE tier of the venue it appeared in. */
export function PaperList({ papers }: { papers: Paper[] }) {
  if (papers.length === 0) return <p className="empty">No papers in this window.</p>
  return (
    <ol className="papers">
      {papers.map((paper) => {
        const link = paperLink(paper)
        return (
          <li key={paper.paper_id}>
            <div className="title">
              {link ? (
                <a href={link} target="_blank" rel="noreferrer">
                  {paper.title}
                </a>
              ) : (
                paper.title
              )}
              {paper.is_retracted && <span className="tag retracted">retracted</span>}
              {paper.is_open_access && <span className="tag oa">open access</span>}
              <RankBadge rank={paper.core_rank} />
            </div>
            <div className="meta">
              {paper.venue ? paper.venue.short_name || paper.venue.name : 'no venue'} · {paper.work_type} · {paper.year}
              {paper.citations > 0 && ` · ${paper.citations} citations`}
            </div>
            <div className="authors">{authorLine(paper.authors.map((author) => author.name))}</div>
            <div className="sources">
              {paper.sources.map((source) => (
                <span key={source.source} className="tag">
                  {source.source}
                </span>
              ))}
              {paper.collections.map((collection) => (
                <span key={collection} className="tag collection">
                  {collection}
                </span>
              ))}
            </div>
          </li>
        )
      })}
    </ol>
  )
}
