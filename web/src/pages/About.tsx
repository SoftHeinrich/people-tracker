import type { Meta } from '../api'
import { formatDate } from '../format'
import { useApi } from '../hooks'

/**
 * What this site is, where the data comes from, and how to have it changed. The removal
 * path is stated because publishing a page about a named person without one is not a
 * thing worth doing.
 */
export function About() {
  const meta = useApi<Meta>('/meta')
  const contact = meta.data?.contact_email

  return (
    <section className="prose">
      <h1>About this site</h1>

      <p>
        This page lists what a watchlist of researchers has published. Every record is assembled from public
        bibliographic sources — OpenAlex, Crossref, Semantic Scholar, arXiv, DBLP, ORCID and the KIT publication
        database — and merged into one record per paper. Nothing here is collected from the researchers themselves.
      </p>

      <p>
        For each person the site also shows which source ids their record carries, which it does not, and the evidence
        the identity was accepted on. That is deliberate: an author id that belongs to a namesake produces a plausible,
        wrong publication list, and an id that covers a fraction of someone’s work reads as coverage while missing the
        rest. Where the evidence was not strong enough, the id is left empty and the gap is shown rather than hidden.
      </p>

      <p>
        Where a paper appeared at a conference the CORE table lists, the site shows that venue’s CORE tier. A tier is a
        property of the venue, read off a local copy of the CORE ranking that the maintainer can open and correct; it is
        never a judgement about a paper or a person, and it is never produced by a language model. Each rank names the
        table entry and edition it came from, so it can be checked. A paper with no tier shown is either not the kind of
        work CORE ranks — a journal article, a preprint, a thesis — or one nothing has looked up yet.
      </p>

      <p>
        Dissertations are not listed. A thesis is a qualification rather than the group’s published output, and one per
        person in a table of papers distorts every count it appears in. They are still in the underlying store, and the
        maintainer’s tools still see them.
      </p>

      <p>
        The site is read-only. Nothing typed into a browser can change it, and it asks search engines not to index it.
      </p>

      <h2>Corrections and removal</h2>
      <p>
        {contact ? (
          <>
            Write to <a href={`mailto:${contact}?subject=people_tracker`}>{contact}</a> to have a record corrected, a
            missing paper looked into, or a person removed from the list entirely. A person is removed on request; no
            reason is needed.
          </>
        ) : (
          <>Ask the maintainer of this deployment to correct a record or remove a person. A person is removed on request.</>
        )}
      </p>

      <h2>How current it is</h2>
      <p>
        {meta.data ? (
          <>
            {meta.data.papers} papers for {meta.data.researchers} researchers. Most recent fetch:{' '}
            {formatDate(meta.data.last_pull_at)}. Sources index new work with a lag of weeks, so a very recent paper may
            not be here yet.
          </>
        ) : (
          'Loading…'
        )}
      </p>

      <p className="version">people_tracker {meta.data?.version ?? ''}</p>
    </section>
  )
}
