import type { CoreRank } from '../api'
import { rankSlug } from '../format'

/**
 * A paper's CORE tier, with its provenance in the tooltip.
 *
 * A rank on its own is a number to be taken on faith; the entry it was read off, the
 * edition and the version of the table in force are what make it checkable, so they
 * travel with it rather than living only in the CLI's `tracker ranks --explain`.
 * `unclassified` is deliberately not rendered: a paper nobody has looked up should look
 * like a paper with no badge, not like a verdict.
 */
export function RankBadge({ rank }: { rank: CoreRank | null }) {
  if (!rank || rank.rank === 'not-applicable') return null
  const detail = [
    rank.entry_key ? `${rank.entry_acronym ?? rank.entry_key} — ${rank.entry_title ?? ''}` : null,
    rank.matched_on ? `matched on “${rank.matched_on}”` : null,
    `${rank.method.replace(/_/g, ' ')}, ${rank.taxonomy_version}`,
  ]
    .filter(Boolean)
    .join('\n')
  return (
    <span className={`tag rank rank-${rankSlug(rank.rank)}`} title={detail}>
      CORE {rank.rank}
    </span>
  )
}
