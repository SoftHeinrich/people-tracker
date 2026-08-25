/** Formatting shared by the views. Pure functions, so `npm test` can check them. */

export function formatDate(value: string | null | undefined): string {
  if (!value) return '—'
  return value.slice(0, 10)
}

/**
 * How stale a record is. A brief that says "nothing in 2025" means something different
 * for a researcher pulled yesterday and one never pulled at all, so the page has to be
 * able to say which.
 */
export function staleness(lastPull: string | null | undefined, now: Date = new Date()): string {
  if (!lastPull) return 'never pulled'
  const days = Math.floor((now.getTime() - new Date(lastPull).getTime()) / 86_400_000)
  if (days <= 0) return 'pulled today'
  if (days === 1) return 'pulled yesterday'
  if (days < 60) return `pulled ${days} days ago`
  return `pulled ${formatDate(lastPull)}`
}

export function authorLine(names: string[], limit = 8): string {
  if (names.length === 0) return 'no authors listed'
  if (names.length <= limit) return names.join(', ')
  return `${names.slice(0, limit).join(', ')} +${names.length - limit} more`
}

export function paperLink(paper: { doi: string | null; arxiv_id: string | null; landing_url: string | null }): string | null {
  if (paper.doi) return `https://doi.org/${paper.doi}`
  if (paper.arxiv_id) return `https://arxiv.org/abs/${paper.arxiv_id}`
  return paper.landing_url
}

/** A CORE rank as a class name: `A*` and `Australasian B` both have to survive it. */
export function rankSlug(rank: string): string {
  return rank.replace(/\*/g, 'star').replace(/[^A-Za-z0-9]+/g, '-').toLowerCase()
}
