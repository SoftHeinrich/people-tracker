"""Canonical data model.

Two record types matter:

* `Paper` — a merged, structured publication record. Every field a downstream
  consumer might want is typed; nothing is stashed in free text. A paper coauthored
  by several tracked researchers is stored once, with `tracked_for` listing them.
* `Researcher` — an entry in the watchlist, carrying the source ids that the pull
  workflow fans out over plus an audit trail of how that identity was resolved.

Models are strict (`extra="forbid"`): an adapter that invents a field fails loudly at
normalization time rather than writing a silently unreadable store.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .textutil import initial, normalize_arxiv_id, normalize_doi, normalize_orcid, normalize_title, stable_hash, surname

SCHEMA_VERSION = 1


class Strict(BaseModel):
    """Base for every model in the store."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# --------------------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------------------


class SourceName(StrEnum):
    OPENALEX = "openalex"
    KITOPEN = "kitopen"
    CROSSREF = "crossref"
    SEMANTIC_SCHOLAR = "semantic_scholar"
    ARXIV = "arxiv"
    DBLP = "dblp"
    ORCID = "orcid"
    HUMAN = "human"


class WorkType(StrEnum):
    JOURNAL_ARTICLE = "journal-article"
    CONFERENCE_PAPER = "conference-paper"
    PREPRINT = "preprint"
    CHAPTER = "chapter"
    BOOK = "book"
    THESIS = "thesis"
    DATASET = "dataset"
    OTHER = "other"


class VenueType(StrEnum):
    JOURNAL = "journal"
    CONFERENCE = "conference"
    WORKSHOP = "workshop"
    PREPRINT_SERVER = "preprint"
    BOOK = "book"
    OTHER = "other"


class OAStatus(StrEnum):
    GOLD = "gold"
    GREEN = "green"
    HYBRID = "hybrid"
    BRONZE = "bronze"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class FlagCode(StrEnum):
    """Reasons a record cannot be accepted on deterministic evidence alone."""

    WEAK_ATTRIBUTION = "weak_attribution"
    FUZZY_DUPLICATE = "fuzzy_duplicate"
    SOURCE_CONFLICT = "source_conflict"
    MISSING_CORE = "missing_core"
    TYPE_AMBIGUOUS = "type_ambiguous"
    IMPLAUSIBLE = "implausible"
    RETRACTION_SIGNAL = "retraction_signal"
    HOMONYM_RISK = "homonym_risk"
    NORMALIZE_FAILED = "normalize_failed"


class FlagSeverity(StrEnum):
    INFO = "info"
    WARN = "warn"
    BLOCK = "block"


class VerificationStatus(StrEnum):
    PENDING = "pending"
    AUTO_OK = "auto_ok"
    LLM_OK = "llm_ok"
    LLM_CORRECTED = "llm_corrected"
    QUARANTINED = "quarantined"
    HUMAN_OK = "human_ok"


class ResearcherStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"


class ResolutionMethod(StrEnum):
    URL = "url"
    LLM_RANKED = "llm_ranked"
    MANUAL = "manual"


# --------------------------------------------------------------------------------------
# Paper sub-models
# --------------------------------------------------------------------------------------


class PaperIds(Strict):
    doi: str | None = None
    arxiv_id: str | None = None
    openalex_id: str | None = None
    s2_corpus_id: str | None = None
    dblp_key: str | None = None
    pmid: str | None = None
    kitopen_id: str | None = None

    @field_validator("doi")
    @classmethod
    def _clean_doi(cls, value: str | None) -> str | None:
        return normalize_doi(value)

    @field_validator("arxiv_id")
    @classmethod
    def _clean_arxiv(cls, value: str | None) -> str | None:
        return normalize_arxiv_id(value)

    @model_validator(mode="after")
    def _unwrap_arxiv_doi(self) -> PaperIds:
        """'10.48550/arXiv.2401.00001' is arXiv's own DataCite DOI, not the publisher's.

        Treating it as the paper's DOI makes the preprint and the published article look
        like two records with contradictory DOIs, so it is filed as the arXiv id instead.
        """
        if self.doi and self.doi.startswith("10.48550/arxiv."):
            if not self.arxiv_id:
                object.__setattr__(self, "arxiv_id", normalize_arxiv_id(self.doi.split("arxiv.", 1)[1]))
            object.__setattr__(self, "doi", None)
        return self

    def any_strong_id(self) -> str | None:
        """The most authoritative external id available, if any."""
        return self.doi or self.arxiv_id or self.openalex_id or self.s2_corpus_id or self.dblp_key


class PaperAuthor(Strict):
    name: str
    position: int
    raw_affiliations: list[str] = Field(default_factory=list)
    orcid: str | None = None
    openalex_id: str | None = None
    s2_author_id: str | None = None
    is_corresponding: bool = False
    tracked_researcher_id: str | None = None

    @field_validator("orcid")
    @classmethod
    def _clean_orcid(cls, value: str | None) -> str | None:
        return normalize_orcid(value)

    @property
    def surname(self) -> str:
        return surname(self.name)


class Venue(Strict):
    name: str
    short_name: str | None = None
    type: VenueType = VenueType.OTHER
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None
    issn: list[str] = Field(default_factory=list)


class OpenAccess(Strict):
    is_oa: bool = False
    status: OAStatus = OAStatus.UNKNOWN
    oa_url: str | None = None
    license: str | None = None


class Citations(Strict):
    count: int = 0
    source: SourceName | None = None
    as_of: date | None = None


class Topic(Strict):
    label: str
    score: float | None = None
    source: SourceName


class Urls(Strict):
    landing: str | None = None
    pdf: str | None = None


class Version(Strict):
    """An earlier incarnation of the work, typically the preprint of a published paper."""

    ids: PaperIds = Field(default_factory=PaperIds)
    published_on: date | None = None
    venue: Venue | None = None
    work_type: WorkType = WorkType.PREPRINT


class SourceRef(Strict):
    """Provenance: this record was seen at this source, in this shape, at this time."""

    source: SourceName
    source_id: str
    fetched_at: datetime
    raw_hash: str


class Flag(Strict):
    code: FlagCode
    severity: FlagSeverity
    detail: str


class Correction(Strict):
    field: str
    old: str | None
    new: str | None


class Verification(Strict):
    status: VerificationStatus = VerificationStatus.PENDING
    checked_by: str | None = None  # "rules", a model id, or "human"
    confidence: float | None = None
    reasoning: str | None = None
    corrections: list[Correction] = Field(default_factory=list)
    # Set by the verification agent when it judges the authorship claim itself; the gate
    # uses it to withdraw an attribution without discarding the paper.
    attribution_ok: bool | None = None
    duplicate_of: str | None = None
    checked_at: datetime | None = None
    run_id: str | None = None


# --------------------------------------------------------------------------------------
# Paper
# --------------------------------------------------------------------------------------


class Paper(Strict):
    paper_id: str
    ids: PaperIds = Field(default_factory=PaperIds)
    title: str
    title_norm: str
    abstract: str | None = None
    authors: list[PaperAuthor] = Field(default_factory=list)
    venue: Venue | None = None
    work_type: WorkType = WorkType.OTHER
    publication_date: date | None = None
    year: int
    open_access: OpenAccess = Field(default_factory=OpenAccess)
    citations: Citations = Field(default_factory=Citations)
    topics: list[Topic] = Field(default_factory=list)
    urls: Urls = Field(default_factory=Urls)
    versions: list[Version] = Field(default_factory=list)
    # Curated collections this paper belongs to, as "<source>:<tag>" — an institutional
    # repository's topic tagging, a funding programme, a group's own reading list. Used to
    # answer "is this paper tagged where it needs to be", which is a reporting question
    # rather than a bibliographic one.
    collections: list[str] = Field(default_factory=list)
    is_retracted: bool = False
    sources: list[SourceRef] = Field(default_factory=list)
    field_provenance: dict[str, str] = Field(default_factory=dict)
    flags: list[Flag] = Field(default_factory=list)
    verification: Verification = Field(default_factory=Verification)
    first_seen: datetime
    last_updated: datetime
    tracked_for: list[str] = Field(default_factory=list)

    @property
    def first_author_surname(self) -> str:
        return self.authors[0].surname if self.authors else ""

    def source_names(self) -> set[SourceName]:
        return {ref.source for ref in self.sources}

    def has_flag(self, code: FlagCode) -> bool:
        return any(flag.code == code for flag in self.flags)


def make_paper_id(ids: PaperIds, title: str, year: int, first_author: str) -> str:
    """Deterministic internal id.

    Prefers a strong external identifier so that the same work keeps the same id no
    matter which source discovered it first; falls back to a hash of the normalized
    title, year and first author. The first author contributes surname *and* given
    initial, so two same-titled papers by different people who share a surname do not
    collapse into one record.
    """
    if ids.doi:
        return f"doi:{ids.doi}"
    if ids.arxiv_id:
        return f"arxiv:{ids.arxiv_id}"
    return "t:" + stable_hash(normalize_title(title), str(year), surname(first_author), initial(first_author))


def new_paper(
    *,
    title: str,
    year: int,
    now: datetime,
    ids: PaperIds | None = None,
    authors: list[PaperAuthor] | None = None,
    **fields: object,
) -> Paper:
    """Construct a `Paper` with the derived fields (`paper_id`, `title_norm`) filled in."""
    ids = ids or PaperIds()
    authors = authors or []
    first_author = authors[0].name if authors else ""
    return Paper(
        paper_id=make_paper_id(ids, title, year, first_author),
        ids=ids,
        title=title,
        title_norm=normalize_title(title),
        authors=authors,
        year=year,
        first_seen=now,
        last_updated=now,
        **fields,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------------------
# Researcher
# --------------------------------------------------------------------------------------


class ResearcherIds(Strict):
    orcid: str | None = None
    openalex: str | None = None
    semantic_scholar: str | None = None
    dblp: str | None = None
    kitopen: str | None = None  # KITopen person id, e.g. 'p3037.105'

    arxiv_author_query: str | None = None
    google_scholar: str | None = None

    @field_validator("orcid")
    @classmethod
    def _clean_orcid(cls, value: str | None) -> str | None:
        return normalize_orcid(value)

    def as_mapping(self) -> dict[SourceName, str]:
        """Source -> native author id, for the sources that can be pulled."""
        mapping: dict[SourceName, str] = {}
        if self.openalex:
            mapping[SourceName.OPENALEX] = self.openalex
        if self.semantic_scholar:
            mapping[SourceName.SEMANTIC_SCHOLAR] = self.semantic_scholar
        if self.dblp:
            mapping[SourceName.DBLP] = self.dblp
        if self.kitopen:
            mapping[SourceName.KITOPEN] = self.kitopen
        if self.orcid:
            mapping[SourceName.ORCID] = self.orcid
        if self.arxiv_author_query:
            mapping[SourceName.ARXIV] = self.arxiv_author_query
        return mapping


class Affiliation(Strict):
    name: str
    ror_id: str | None = None
    role: str | None = None
    start_year: int | None = None
    end_year: int | None = None


class Resolution(Strict):
    """Audit trail for why this identity was accepted."""

    method: ResolutionMethod
    confidence: float
    evidence: list[str] = Field(default_factory=list)
    alternatives_rejected: list[str] = Field(default_factory=list)
    resolved_at: datetime | None = None


class Researcher(Strict):
    researcher_id: str
    display_name: str
    name_variants: list[str] = Field(default_factory=list)
    ids: ResearcherIds = Field(default_factory=ResearcherIds)
    affiliations: list[Affiliation] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    # Cohorts this person belongs to — a lab, a research programme, an imported list.
    # `tracker pull --group` and the coverage report work per group.
    groups: list[str] = Field(default_factory=list)
    homepage: str | None = None
    # Ids at systems this tool does not pull from (a KIT publication-database person id,
    # an institutional profile), kept so a record can be traced back to its source list.
    external_ids: dict[str, str] = Field(default_factory=dict)
    status: ResearcherStatus = ResearcherStatus.ACTIVE
    added_at: datetime
    added_by_input: str
    resolution: Resolution
    last_pull_at: datetime | None = None
    paper_count: int = 0

    def shares_id_with(self, other: Researcher) -> bool:
        """True when any source id matches — used to update instead of duplicating."""
        mine = self.ids.model_dump(exclude_none=True)
        theirs = other.ids.model_dump(exclude_none=True)
        return any(theirs.get(key) == value for key, value in mine.items())


class QuarantineRecord(Strict):
    """A record the gate refused to commit, kept in full so a human can adjudicate it."""

    paper: Paper
    reason: str
    researcher_ids: list[str] = Field(default_factory=list)
    run_id: str | None = None
    quarantined_at: datetime


class ResearcherBase(Strict):
    """Envelope written to `researchers.json`, versioned so the file can be migrated."""

    version: int = SCHEMA_VERSION
    researchers: list[Researcher] = Field(default_factory=list)
