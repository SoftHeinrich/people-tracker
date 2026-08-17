"""Semantic Scholar adapter.

Best source for abstracts and citation counts, and its `externalIds` block is the
cheapest way to cross-link a paper to its DOI, arXiv id and PubMed id at once. Author
entities exist, so attribution can be by id rather than by name.

Without an API key the public endpoint allows roughly one request per second and answers
429 otherwise, so requests here are throttled harder than the default.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Any

from ..models import (
    Citations,
    OpenAccess,
    Paper,
    PaperAuthor,
    PaperIds,
    SourceName,
    Topic,
    Urls,
    Venue,
    VenueType,
    WorkType,
    new_paper,
)
from ..textutil import normalize_arxiv_id, normalize_doi, normalize_orcid
from .base import AuthorCandidate, AuthorProfile, Hints, NormalizationError, RawWork, SourceAdapter

API = "https://api.semanticscholar.org/graph/v1"
PAGE_SIZE = 100
MIN_INTERVAL = 1.1  # public rate limit is ~1 request/second

# `aliases` is accepted on the author *detail* endpoint but rejected by author/search with
# a 400, which silently cost us every Semantic Scholar id until a live run showed it.
AUTHOR_SEARCH_FIELDS = "name,affiliations,homepage,paperCount,citationCount,hIndex,externalIds"
AUTHOR_FIELDS = "name,aliases,affiliations,homepage,paperCount,citationCount,hIndex,externalIds"
PAPER_FIELDS = (
    "paperId,externalIds,title,abstract,year,publicationDate,venue,publicationVenue,journal,"
    "publicationTypes,citationCount,isOpenAccess,openAccessPdf,fieldsOfStudy,s2FieldsOfStudy,"
    "authors.authorId,authors.name"
)

_PUBLICATION_TYPE = {
    "JournalArticle": WorkType.JOURNAL_ARTICLE,
    "Conference": WorkType.CONFERENCE_PAPER,
    "Book": WorkType.BOOK,
    "BookSection": WorkType.CHAPTER,
    "Thesis": WorkType.THESIS,
    "Dataset": WorkType.DATASET,
}


class SemanticScholarAdapter(SourceAdapter):
    name = SourceName.SEMANTIC_SCHOLAR

    def parse_url(self, url: str) -> str | None:
        lowered = url.lower()
        if "semanticscholar.org/author/" not in lowered:
            return None
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        return tail if tail.isdigit() else None

    def _headers(self) -> dict[str, str]:
        key = self.http.settings.semantic_scholar_api_key
        return {"x-api-key": key} if key else {}

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        return self.http.get_json(f"{API}/{path}", params=params, headers=self._headers(), min_interval=MIN_INTERVAL)

    # -- identity ---------------------------------------------------------------

    def search_authors(self, name: str, hints: Hints, limit: int = 10) -> list[AuthorCandidate]:
        payload = self._get(
            "author/search", {"query": name, "limit": min(limit, 10), "fields": AUTHOR_SEARCH_FIELDS}
        )
        candidates = [self._to_candidate(entry) for entry in payload.get("data", [])]
        for candidate in candidates[: min(limit, 8)]:
            self.attach_samples(candidate)
        return candidates

    def _to_candidate(self, entry: dict[str, Any]) -> AuthorCandidate:
        external = entry.get("externalIds") or {}
        return AuthorCandidate(
            source=self.name,
            author_id=str(entry.get("authorId") or ""),
            display_name=entry.get("name") or "",
            alternate_names=list(entry.get("aliases") or []),
            affiliations=list(entry.get("affiliations") or []),
            orcid=normalize_orcid(external.get("ORCID")),
            works_count=entry.get("paperCount"),
            cited_by_count=entry.get("citationCount"),
            h_index=entry.get("hIndex"),
            url=f"https://www.semanticscholar.org/author/{entry.get('authorId')}",
        )

    def attach_samples(self, candidate: AuthorCandidate) -> None:
        if not candidate.author_id:
            return
        payload = self._get(
            f"author/{candidate.author_id}/papers",
            {"limit": 10, "fields": "title,year,externalIds,authors.name"},
        )
        years: list[int] = []
        coauthors: dict[str, int] = {}
        for paper in payload.get("data", []):
            if paper.get("title") and len(candidate.top_titles) < 5:
                candidate.top_titles.append(paper["title"])
            doi = normalize_doi((paper.get("externalIds") or {}).get("DOI"))
            if doi and len(candidate.sample_dois) < 10:
                candidate.sample_dois.append(doi)
            if paper.get("year"):
                years.append(int(paper["year"]))
            for author in paper.get("authors") or []:
                other = author.get("name")
                if other and other != candidate.display_name:
                    coauthors[other] = coauthors.get(other, 0) + 1
        if years:
            candidate.first_year, candidate.last_year = min(years), max(years)
        candidate.top_coauthors = [name for name, _ in sorted(coauthors.items(), key=lambda kv: -kv[1])[:8]]

    def fetch_author(self, author_id: str) -> AuthorProfile:
        payload = self._get(f"author/{author_id}", {"fields": AUTHOR_FIELDS})
        external = payload.get("externalIds") or {}
        return AuthorProfile(
            source=self.name,
            author_id=str(payload.get("authorId") or author_id),
            display_name=payload.get("name") or "",
            alternate_names=list(payload.get("aliases") or []),
            affiliations=list(payload.get("affiliations") or []),
            orcid=normalize_orcid(external.get("ORCID")),
            works_count=payload.get("paperCount"),
            url=f"https://www.semanticscholar.org/author/{author_id}",
            external_ids={key: str(value) for key, value in external.items() if value},
        )

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        offset = 0
        while True:
            payload = self._get(
                f"author/{author_id}/papers",
                {"offset": offset, "limit": PAGE_SIZE, "fields": PAPER_FIELDS},
            )
            batch = payload.get("data", [])
            for paper in batch:
                if since and not _after(paper, since):
                    continue
                paper_id = paper.get("paperId")
                if paper_id:
                    yield RawWork(source=self.name, source_id=str(paper_id), payload=paper)
            offset = payload.get("next")
            if not offset or not batch:
                return

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        paper = raw.payload
        title = (paper.get("title") or "").strip()
        if not title:
            raise NormalizationError(self.name, raw.source_id, "record has no title")
        year = paper.get("year") or _year_from_date(paper.get("publicationDate"))
        if not year:
            raise NormalizationError(self.name, raw.source_id, "record has no publication year")

        external = paper.get("externalIds") or {}
        result = new_paper(
            title=title,
            year=int(year),
            now=raw.fetched_at,
            ids=PaperIds(
                doi=normalize_doi(external.get("DOI")),
                arxiv_id=normalize_arxiv_id(external.get("ArXiv")),
                s2_corpus_id=str(external.get("CorpusId") or raw.source_id),
                pmid=str(external["PubMed"]) if external.get("PubMed") else None,
            ),
            authors=_authors(paper),
            abstract=paper.get("abstract"),
            venue=_venue(paper),
            work_type=_work_type(paper),
            publication_date=_parse_date(paper.get("publicationDate")),
            open_access=OpenAccess(
                is_oa=bool(paper.get("isOpenAccess")),
                oa_url=(paper.get("openAccessPdf") or {}).get("url"),
            ),
            citations=Citations(
                count=int(paper.get("citationCount") or 0),
                source=SourceName.SEMANTIC_SCHOLAR,
                as_of=raw.fetched_at.date(),
            ),
            topics=_topics(paper),
            urls=Urls(
                landing=f"https://www.semanticscholar.org/paper/{raw.source_id}",
                pdf=(paper.get("openAccessPdf") or {}).get("url"),
            ),
            sources=[raw.source_ref()],
        )
        result.field_provenance = {
            field: str(self.name) for field in ("title", "abstract", "citations", "topics", "authors")
        }
        return result


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _year_from_date(value: str | None) -> int | None:
    parsed = _parse_date(value)
    return parsed.year if parsed else None


def _after(paper: dict[str, Any], since: date) -> bool:
    """S2 has no server-side date filter on this endpoint, so filter client-side."""
    published = _parse_date(paper.get("publicationDate"))
    if published is not None:
        return published >= since
    year = paper.get("year")
    return bool(year) and int(year) >= since.year


def _authors(paper: dict[str, Any]) -> list[PaperAuthor]:
    authors: list[PaperAuthor] = []
    for position, entry in enumerate(paper.get("authors") or []):
        name = entry.get("name")
        if not name:
            continue
        external = entry.get("externalIds") or {}
        authors.append(
            PaperAuthor(
                name=name,
                position=position,
                orcid=normalize_orcid(external.get("ORCID")),
                s2_author_id=str(entry["authorId"]) if entry.get("authorId") else None,
            )
        )
    return authors


def _venue(paper: dict[str, Any]) -> Venue | None:
    block = paper.get("publicationVenue") or {}
    journal = paper.get("journal") or {}
    name = block.get("name") or paper.get("venue") or journal.get("name")
    if not name:
        return None
    kind = (block.get("type") or "").lower()
    venue_type = {
        "journal": VenueType.JOURNAL,
        "conference": VenueType.CONFERENCE,
        "workshop": VenueType.WORKSHOP,
        "book": VenueType.BOOK,
    }.get(kind, VenueType.OTHER)
    return Venue(
        name=name,
        short_name=(block.get("alternate_names") or [None])[0] if block.get("alternate_names") else None,
        type=venue_type,
        volume=journal.get("volume"),
        pages=journal.get("pages"),
        issn=[block["issn"]] if block.get("issn") else [],
    )


def _work_type(paper: dict[str, Any]) -> WorkType:
    types = paper.get("publicationTypes") or []
    for declared in types:
        mapped = _PUBLICATION_TYPE.get(declared)
        if mapped:
            return mapped
    external = paper.get("externalIds") or {}
    if external.get("ArXiv") and not external.get("DOI"):
        return WorkType.PREPRINT
    return WorkType.OTHER


def _topics(paper: dict[str, Any]) -> list[Topic]:
    labels: list[str] = list(paper.get("fieldsOfStudy") or [])
    for entry in paper.get("s2FieldsOfStudy") or []:
        category = entry.get("category")
        if category and category not in labels:
            labels.append(category)
    return [Topic(label=label, source=SourceName.SEMANTIC_SCHOLAR) for label in labels[:8]]
