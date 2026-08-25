import { describe, expect, it } from 'vitest'
import { authorLine, paperLink, rankSlug, staleness } from './format'

describe('staleness', () => {
  const now = new Date('2026-08-18T00:00:00Z')

  it('distinguishes never pulled from quiet', () => {
    expect(staleness(null, now)).toBe('never pulled')
  })

  it('counts recent days', () => {
    expect(staleness('2026-08-17T00:00:00Z', now)).toBe('pulled yesterday')
    expect(staleness('2026-08-08T00:00:00Z', now)).toBe('pulled 10 days ago')
  })

  it('falls back to a date once the count stops meaning anything', () => {
    expect(staleness('2025-01-01T00:00:00Z', now)).toBe('pulled 2025-01-01')
  })
})

describe('authorLine', () => {
  it('truncates long author lists', () => {
    expect(authorLine(['a', 'b', 'c'], 2)).toBe('a, b +1 more')
  })

  it('says so when there are none', () => {
    expect(authorLine([])).toBe('no authors listed')
  })
})

describe('paperLink', () => {
  it('prefers the DOI, then arXiv, then the landing page', () => {
    expect(paperLink({ doi: '10.1/x', arxiv_id: '1234.5', landing_url: 'https://e.org' })).toBe('https://doi.org/10.1/x')
    expect(paperLink({ doi: null, arxiv_id: '1234.5', landing_url: 'https://e.org' })).toBe('https://arxiv.org/abs/1234.5')
    expect(paperLink({ doi: null, arxiv_id: null, landing_url: 'https://e.org' })).toBe('https://e.org')
    expect(paperLink({ doi: null, arxiv_id: null, landing_url: null })).toBeNull()
  })
})

describe('rankSlug', () => {
  it('survives the two ranks that are not identifiers', () => {
    expect(rankSlug('A*')).toBe('astar')
    expect(rankSlug('Australasian B')).toBe('australasian-b')
    expect(rankSlug('not-applicable')).toBe('not-applicable')
  })
})
