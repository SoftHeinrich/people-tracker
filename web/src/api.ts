/**
 * The typed shape of the read-only API.
 *
 * These types mirror `tracker/api/schema.py`, which is deliberately a hand-written
 * projection of the stored record rather than the record itself: verification verdicts
 * and flags never leave the server, so there is nothing here to render them with.
 */

export interface Author {
  name: string
  position: number
  orcid: string | null
  affiliations: string[]
  is_corresponding: boolean
  tracked_researcher_id: string | null
}

export interface Venue {
  name: string
  short_name: string | null
  type: string
  volume: string | null
  issue: string | null
  pages: string | null
  publisher: string | null
}

export interface SourceRef {
  source: string
  source_id: string
  fetched_at: string
}

/**
 * The CORE rank of the venue, and what it was read off. There is no `checked_by` and no
 * `reasoning` here because the server does not send them: a tier comes from a table a
 * reader can open, and that is the half of a classification that may be published.
 */
export interface CoreRank {
  rank: string
  method: string
  entry_key: string | null
  entry_acronym: string | null
  entry_title: string | null
  edition: string | null
  matched_on: string | null
  taxonomy_version: string
}

export interface Paper {
  paper_id: string
  title: string
  abstract: string | null
  year: number
  publication_date: string | null
  work_type: string
  venue: Venue | null
  authors: Author[]
  doi: string | null
  arxiv_id: string | null
  is_open_access: boolean
  oa_url: string | null
  citations: number
  topics: string[]
  landing_url: string | null
  pdf_url: string | null
  collections: string[]
  is_retracted: boolean
  /** null when no classify run has reached this paper — not the same as `unknown`. */
  core_rank: CoreRank | null
  sources: SourceRef[]
  field_provenance: Record<string, string>
  tracked_for: string[]
  first_seen: string
  last_updated: string
}

export interface Evidence {
  method: string
  confidence: number
  evidence: string[]
  alternatives_rejected: string[]
  resolved_at: string | null
}

export interface Researcher {
  researcher_id: string
  display_name: string
  name_variants: string[]
  affiliation: string | null
  affiliations: string[]
  fields: string[]
  groups: string[]
  homepage: string | null
  status: string
  ids: Record<string, string>
  missing_ids: string[]
  paper_count: number
  last_pull_at: string | null
  evidence: Evidence | null
}

export interface Breakdowns {
  by_year: Record<string, number>
  by_work_type: Record<string, number>
  by_venue: Record<string, number>
  by_source: Record<string, number>
  by_collection: Record<string, number>
  coauthors: Record<string, number>
  open_access: Record<string, number>
  by_core_rank: Record<string, number>
  citations: number
}

export interface Brief {
  scope: string
  researcher_ids: string[]
  start: string | null
  end: string | null
  total: number
  corpus_size: number
  newly_seen: number
  last_pull: Record<string, string | null>
  breakdowns: Breakdowns
  papers: Paper[]
  limit: number
  offset: number
}

export interface PaperPage {
  total: number
  limit: number
  offset: number
  papers: Paper[]
}

export interface CoverageRow {
  researcher_id: string
  display_name: string
  papers: number
  per_source: Record<string, number>
  per_collection: Record<string, number>
}

export interface Coverage {
  group: string | null
  since_year: number | null
  sources: string[]
  collections: string[]
  rows: CoverageRow[]
  totals: CoverageRow
}

export interface RankRow {
  researcher_id: string
  display_name: string
  papers: number
  per_rank: Record<string, number>
}

export interface Ranks {
  group: string | null
  since_year: number | null
  ranks: string[]
  rows: RankRow[]
  totals: RankRow
  classified: number
  unclassified: number
  taxonomy_versions: string[]
}

export interface Gaps {
  source: string
  group: string | null
  total: number
  papers: { researcher_id: string; paper_id: string; title: string; year: number; doi: string | null }[]
}

export interface Meta {
  version: string
  papers: number
  researchers: number
  groups: string[]
  sources: string[]
  last_pull_at: string | null
  contact_email: string | null
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

/** A 404 here is information — a mistyped id, an empty group — so it is carried, not swallowed. */
export async function get<T>(path: string, params: Record<string, string | number | undefined> = {}): Promise<T> {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') query.set(key, String(value))
  }
  const url = `/api/v1${path}${query.toString() ? `?${query}` : ''}`
  const response = await fetch(url)
  if (!response.ok) {
    let detail = response.statusText
    try {
      detail = (await response.json()).detail ?? detail
    } catch {
      /* a non-JSON error body is still an error */
    }
    throw new ApiError(response.status, detail)
  }
  return (await response.json()) as T
}

export function exportUrl(kind: 'csv' | 'bib', params: Record<string, string | number | undefined>): string {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') query.set(key, String(value))
  }
  return `/api/v1/papers.${kind}${query.toString() ? `?${query}` : ''}`
}
