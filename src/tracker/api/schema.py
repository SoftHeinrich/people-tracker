"""What a paper and a person look like over the wire.

These models are the public contract, and they are written out by hand rather than
derived from `models.Paper` on purpose: the stored record carries the verification
verdict, the flags that provoked it and the model that signed it, and those are
statements *about* a named person's paper made by a language model. They are for the
maintainer, in the CLI. Deriving the response from the stored model would ship every
future internal field to the internet by default; this way adding one is a deliberate
act. `tests/test_api.py` asserts the omission rather than trusting it.

What is kept is the provenance: which sources hold the record, which source won each
field, and — for a researcher — the evidence their identity was accepted on. That
provenance is the thing this tool has that a BibTeX export does not.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel

from ..classify.models import RankAssignment
from ..models import Paper, Researcher, SourceName


class AuthorOut(BaseModel):
    name: str
    position: int
    orcid: str | None = None
    affiliations: list[str] = []
    is_corresponding: bool = False
    #: Set when this author is somebody on the watchlist.
    tracked_researcher_id: str | None = None


class VenueOut(BaseModel):
    name: str
    short_name: str | None = None
    type: str
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None


class SourceOut(BaseModel):
    """Where the record was seen. The raw payload hash stays internal."""

    source: str
    source_id: str
    fetched_at: datetime


class VersionOut(BaseModel):
    """An earlier incarnation — usually the preprint a published record absorbed."""

    doi: str | None = None
    arxiv_id: str | None = None
    published_on: date | None = None
    venue: str | None = None
    work_type: str


class RankOut(BaseModel):
    """The CORE rank of the venue a paper appeared in, and what it was read off.

    A rank may be published where a verification verdict may not, and the difference is
    what the statement is about: a verdict is a language model's judgement about a named
    person's authorship, a rank is a property of a *venue* read out of a table any reader
    can open (`data/core_ranks.json`). What is left behind here is the part that would be
    a model speaking — `checked_by`, which names the model that matched the venue, and
    `reasoning`, its prose. What is kept is what makes the rank checkable: the entry it
    came from, the edition, and the version of the table in force when it was made, which
    are the same three `tracker ranks --recheck` re-derives it from.
    """

    rank: str
    #: How the venue was placed: an exact acronym, an alias, a title, or a model choosing
    #: among candidates the table itself produced. Published as provenance, not judgement.
    method: str
    entry_key: str | None = None
    entry_acronym: str | None = None
    entry_title: str | None = None
    edition: str | None = None
    #: The venue string that matched, so a rank that looks wrong can be traced to it.
    matched_on: str | None = None
    taxonomy_version: str


class PaperOut(BaseModel):
    paper_id: str
    title: str
    abstract: str | None = None
    year: int
    publication_date: date | None = None
    work_type: str
    venue: VenueOut | None = None
    authors: list[AuthorOut] = []
    doi: str | None = None
    arxiv_id: str | None = None
    openalex_id: str | None = None
    dblp_key: str | None = None
    kitopen_id: str | None = None
    pmid: str | None = None
    is_open_access: bool = False
    oa_url: str | None = None
    citations: int = 0
    topics: list[str] = []
    landing_url: str | None = None
    pdf_url: str | None = None
    collections: list[str] = []
    versions: list[VersionOut] = []
    is_retracted: bool = False
    #: None when the paper has no stored classification — nobody has run `tracker
    #: classify` over it yet. Distinct from a rank of `unknown` (looked up, not in the
    #: table) and `not-applicable` (not the kind of work CORE ranks).
    core_rank: RankOut | None = None
    sources: list[SourceOut] = []
    #: field name -> the source whose value won the merge.
    field_provenance: dict[str, str] = {}
    tracked_for: list[str] = []
    first_seen: datetime
    last_updated: datetime


class EvidenceOut(BaseModel):
    """Why this identity was accepted — the answer to 'is this the right person?'."""

    method: str
    confidence: float
    evidence: list[str] = []
    alternatives_rejected: list[str] = []
    resolved_at: datetime | None = None


class ResearcherOut(BaseModel):
    researcher_id: str
    display_name: str
    name_variants: list[str] = []
    affiliation: str | None = None
    affiliations: list[str] = []
    fields: list[str] = []
    groups: list[str] = []
    homepage: str | None = None
    status: str
    ids: dict[str, str] = {}
    #: Sources this tool can pull from that hold no id for this person. An id the
    #: evidence could not confirm is left empty rather than guessed, so the gap is
    #: part of the record and is published as such.
    missing_ids: list[str] = []
    paper_count: int = 0
    last_pull_at: datetime | None = None
    evidence: EvidenceOut | None = None


class BreakdownsOut(BaseModel):
    by_year: dict[str, int] = {}
    by_work_type: dict[str, int] = {}
    by_venue: dict[str, int] = {}
    by_source: dict[str, int] = {}
    by_collection: dict[str, int] = {}
    coauthors: dict[str, int] = {}
    open_access: dict[str, int] = {}
    by_core_rank: dict[str, int] = {}
    citations: int = 0


class BriefOut(BaseModel):
    scope: str
    researcher_ids: list[str]
    start: date | None = None
    end: date | None = None
    total: int
    corpus_size: int
    newly_seen: int
    #: When each researcher in scope was last pulled. An empty window and a stale record
    #: look identical in a table, so the page has to be able to say which it is.
    last_pull: dict[str, datetime | None] = {}
    breakdowns: BreakdownsOut
    papers: list[PaperOut] = []
    limit: int
    offset: int


class PaperPage(BaseModel):
    total: int
    limit: int
    offset: int
    papers: list[PaperOut] = []


class CoverageRowOut(BaseModel):
    researcher_id: str
    display_name: str
    papers: int
    per_source: dict[str, int] = {}
    per_collection: dict[str, int] = {}


class CoverageOut(BaseModel):
    group: str | None = None
    since_year: int | None = None
    sources: list[str] = []
    collections: list[str] = []
    rows: list[CoverageRowOut] = []
    totals: CoverageRowOut


class RankRowOut(BaseModel):
    researcher_id: str
    display_name: str
    papers: int
    per_rank: dict[str, int] = {}


class RanksOut(BaseModel):
    group: str | None = None
    since_year: int | None = None
    #: Column order, best tier first, then this tool's two labels and `unclassified`.
    ranks: list[str] = []
    rows: list[RankRowOut] = []
    totals: RankRowOut
    classified: int = 0
    unclassified: int = 0
    #: Every table version the stored assignments in scope name. More than one means the
    #: table moved between runs — `tracker ranks --recheck` is the command that says how.
    taxonomy_versions: list[str] = []


class GapPaperOut(BaseModel):
    researcher_id: str
    paper_id: str
    title: str
    year: int
    doi: str | None = None


class GapsOut(BaseModel):
    source: str
    group: str | None = None
    total: int
    papers: list[GapPaperOut] = []


class MetaOut(BaseModel):
    version: str
    papers: int
    researchers: int
    groups: list[str] = []
    sources: list[str] = []
    last_pull_at: datetime | None = None
    contact_email: str | None = None


# --------------------------------------------------------------------------------------
# Converters
# --------------------------------------------------------------------------------------


def rank_out(assignment: RankAssignment) -> RankOut:
    return RankOut(
        rank=str(assignment.rank),
        method=str(assignment.method),
        entry_key=assignment.entry_key,
        entry_acronym=assignment.entry_acronym,
        entry_title=assignment.entry_title,
        edition=assignment.edition,
        matched_on=assignment.matched_on,
        taxonomy_version=assignment.taxonomy_version,
    )


def paper_out(paper: Paper, assignment: RankAssignment | None = None) -> PaperOut:
    return PaperOut(
        paper_id=paper.paper_id,
        title=paper.title,
        abstract=paper.abstract,
        year=paper.year,
        publication_date=paper.publication_date,
        work_type=str(paper.work_type),
        venue=(
            VenueOut(
                name=paper.venue.name,
                short_name=paper.venue.short_name,
                type=str(paper.venue.type),
                volume=paper.venue.volume,
                issue=paper.venue.issue,
                pages=paper.venue.pages,
                publisher=paper.venue.publisher,
            )
            if paper.venue
            else None
        ),
        authors=[
            AuthorOut(
                name=author.name,
                position=author.position,
                orcid=author.orcid,
                affiliations=list(author.raw_affiliations),
                is_corresponding=author.is_corresponding,
                tracked_researcher_id=author.tracked_researcher_id,
            )
            for author in paper.authors
        ],
        doi=paper.ids.doi,
        arxiv_id=paper.ids.arxiv_id,
        openalex_id=paper.ids.openalex_id,
        dblp_key=paper.ids.dblp_key,
        kitopen_id=paper.ids.kitopen_id,
        pmid=paper.ids.pmid,
        is_open_access=paper.open_access.is_oa,
        oa_url=paper.open_access.oa_url,
        citations=paper.citations.count,
        topics=[topic.label for topic in paper.topics],
        landing_url=paper.urls.landing,
        pdf_url=paper.urls.pdf,
        collections=list(paper.collections),
        versions=[
            VersionOut(
                doi=version.ids.doi,
                arxiv_id=version.ids.arxiv_id,
                published_on=version.published_on,
                venue=version.venue.name if version.venue else None,
                work_type=str(version.work_type),
            )
            for version in paper.versions
        ],
        is_retracted=paper.is_retracted,
        core_rank=rank_out(assignment) if assignment else None,
        sources=[
            SourceOut(source=str(ref.source), source_id=ref.source_id, fetched_at=ref.fetched_at)
            for ref in paper.sources
        ],
        field_provenance=dict(paper.field_provenance),
        tracked_for=list(paper.tracked_for),
        first_seen=paper.first_seen,
        last_updated=paper.last_updated,
    )


def _missing_ids(researcher: Researcher) -> list[str]:
    held = set(researcher.ids.as_mapping())
    pullable = {
        SourceName.OPENALEX,
        SourceName.SEMANTIC_SCHOLAR,
        SourceName.DBLP,
        SourceName.ORCID,
        SourceName.KITOPEN,
    }
    return sorted(str(source) for source in pullable - held)


def researcher_out(researcher: Researcher, *, with_evidence: bool = True) -> ResearcherOut:
    affiliations = [affiliation.name for affiliation in researcher.affiliations]
    return ResearcherOut(
        researcher_id=researcher.researcher_id,
        display_name=researcher.display_name,
        name_variants=list(researcher.name_variants),
        affiliation=affiliations[0] if affiliations else None,
        affiliations=affiliations,
        fields=list(researcher.fields),
        groups=list(researcher.groups),
        homepage=researcher.homepage,
        status=str(researcher.status),
        ids={str(source): value for source, value in researcher.ids.as_mapping().items()},
        missing_ids=_missing_ids(researcher),
        paper_count=researcher.paper_count,
        last_pull_at=researcher.last_pull_at,
        evidence=(
            EvidenceOut(
                method=str(researcher.resolution.method),
                confidence=researcher.resolution.confidence,
                evidence=list(researcher.resolution.evidence),
                alternatives_rejected=list(researcher.resolution.alternatives_rejected),
                resolved_at=researcher.resolution.resolved_at,
            )
            if with_evidence
            else None
        ),
    )
