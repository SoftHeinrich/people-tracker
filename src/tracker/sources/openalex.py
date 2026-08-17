"""OpenAlex adapter — the reference implementation.

OpenAlex is the primary source: it has real author entities (so attribution is by id,
not by name string), broad coverage across fields, cursor pagination, topics and open
access status, and no API key. The contact address in the `mailto` parameter puts us in
the polite pool.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date
from typing import Any

from ..models import (
    Citations,
    OAStatus,
    OpenAccess,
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
from ..models import Paper
from ..textutil import normalize_doi, normalize_orcid
from .base import AuthorCandidate, AuthorProfile, Hints, NormalizationError, RawWork, SourceAdapter

API = "https://api.openalex.org"
PAGE_SIZE = 200

_AUTHOR_URL = re.compile(r"openalex\.org/(?:authors/)?(A\d+)", re.IGNORECASE)
_ID_TAIL = re.compile(r"([AWSI]\d+)$", re.IGNORECASE)

_WORK_TYPE = {
    "article": WorkType.JOURNAL_ARTICLE,
    "journal-article": WorkType.JOURNAL_ARTICLE,
    "proceedings-article": WorkType.CONFERENCE_PAPER,
    "preprint": WorkType.PREPRINT,
    "book-chapter": WorkType.CHAPTER,
    "book": WorkType.BOOK,
    "dissertation": WorkType.THESIS,
    "dataset": WorkType.DATASET,
}

_VENUE_TYPE = {
    "journal": VenueType.JOURNAL,
    "conference": VenueType.CONFERENCE,
    "repository": VenueType.PREPRINT_SERVER,
    "book series": VenueType.BOOK,
    "ebook platform": VenueType.BOOK,
}

_OA_STATUS = {
    "gold": OAStatus.GOLD,
    "green": OAStatus.GREEN,
    "hybrid": OAStatus.HYBRID,
    "bronze": OAStatus.BRONZE,
    "closed": OAStatus.CLOSED,
}


def short_id(value: str | None) -> str | None:
    """'https://openalex.org/A123' -> 'A123'."""
    if not value:
        return None
    match = _ID_TAIL.search(value.strip().rstrip("/"))
    return match.group(1).upper() if match else value.strip()


def reconstruct_abstract(inverted: dict[str, list[int]] | None) -> str | None:
    """OpenAlex ships abstracts as an inverted index; rebuild the running text."""
    if not inverted:
        return None
    positions: list[tuple[int, str]] = [(pos, word) for word, spots in inverted.items() for pos in spots]
    if not positions:
        return None
    positions.sort()
    return " ".join(word for _, word in positions)


class OpenAlexAdapter(SourceAdapter):
    name = SourceName.OPENALEX

    # -- identity ---------------------------------------------------------------

    def parse_url(self, url: str) -> str | None:
        match = _AUTHOR_URL.search(url)
        return match.group(1).upper() if match else None

    def _params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = dict(extra or {})
        email = self.http.settings.contact_email
        if email:
            params["mailto"] = email
        return params

    def search_authors(self, name: str, hints: Hints, limit: int = 10) -> list[AuthorCandidate]:
        payload = self.http.get_json(
            f"{API}/authors",
            params=self._params({"search": name, "per-page": min(limit, 25)}),
        )
        candidates = [self._to_candidate(entry) for entry in payload.get("results", [])]
        for candidate in candidates[: min(limit, 8)]:
            self.attach_samples(candidate)
        return candidates

    def _to_candidate(self, entry: dict[str, Any]) -> AuthorCandidate:
        stats = entry.get("summary_stats") or {}
        return AuthorCandidate(
            source=self.name,
            author_id=short_id(entry.get("id")) or "",
            display_name=entry.get("display_name") or "",
            alternate_names=list(entry.get("display_name_alternatives") or []),
            affiliations=self._affiliation_names(entry),
            orcid=normalize_orcid(entry.get("orcid")),
            works_count=entry.get("works_count"),
            cited_by_count=entry.get("cited_by_count"),
            h_index=stats.get("h_index"),
            url=entry.get("id"),
        )

    @staticmethod
    def _affiliation_names(entry: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for affiliation in entry.get("affiliations") or []:
            institution = (affiliation.get("institution") or {}).get("display_name")
            if institution and institution not in names:
                names.append(institution)
        for institution in entry.get("last_known_institutions") or []:
            display = institution.get("display_name")
            if display and display not in names:
                names.append(display)
        return names

    def attach_samples(self, candidate: AuthorCandidate) -> None:
        """Recent titles and frequent coauthors — the strongest disambiguation signal."""
        if not candidate.author_id:
            return
        payload = self.http.get_json(
            f"{API}/works",
            params=self._params(
                {
                    "filter": f"author.id:{candidate.author_id}",
                    "sort": "publication_date:desc",
                    "per-page": 10,
                    "select": "title,publication_year,doi,authorships",
                }
            ),
        )
        years: list[int] = []
        coauthors: dict[str, int] = {}
        for work in payload.get("results", []):
            title = work.get("title")
            if title and len(candidate.top_titles) < 5:
                candidate.top_titles.append(title)
            doi = normalize_doi(work.get("doi"))
            if doi and len(candidate.sample_dois) < 10:
                candidate.sample_dois.append(doi)
            if work.get("publication_year"):
                years.append(int(work["publication_year"]))
            for authorship in work.get("authorships") or []:
                other = (authorship.get("author") or {}).get("display_name")
                if other and other != candidate.display_name:
                    coauthors[other] = coauthors.get(other, 0) + 1
        if years:
            candidate.first_year = min(years)
            candidate.last_year = max(years)
        candidate.top_coauthors = [name for name, _ in sorted(coauthors.items(), key=lambda kv: -kv[1])[:8]]

    def fetch_author(self, author_id: str) -> AuthorProfile:
        key = author_id if author_id.upper().startswith("A") else f"orcid:{author_id}"
        payload = self.http.get_json(f"{API}/authors/{key}", params=self._params())
        return AuthorProfile(
            source=self.name,
            author_id=short_id(payload.get("id")) or author_id,
            display_name=payload.get("display_name") or "",
            alternate_names=list(payload.get("display_name_alternatives") or []),
            affiliations=self._affiliation_names(payload),
            orcid=normalize_orcid(payload.get("orcid")),
            works_count=payload.get("works_count"),
            url=payload.get("id"),
            external_ids={k: str(v) for k, v in (payload.get("ids") or {}).items() if v},
        )

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        filters = [f"author.id:{short_id(author_id)}"]
        if since:
            filters.append(f"from_publication_date:{since.isoformat()}")
        cursor = "*"
        while cursor:
            payload = self.http.get_json(
                f"{API}/works",
                params=self._params({"filter": ",".join(filters), "per-page": PAGE_SIZE, "cursor": cursor}),
            )
            for work in payload.get("results", []):
                work_id = short_id(work.get("id"))
                if work_id:
                    yield RawWork(source=self.name, source_id=work_id, payload=work)
            cursor = (payload.get("meta") or {}).get("next_cursor")

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        work = raw.payload
        title = (work.get("title") or work.get("display_name") or "").strip()
        if not title:
            raise NormalizationError(self.name, raw.source_id, "record has no title")
        year = work.get("publication_year")
        if not year:
            raise NormalizationError(self.name, raw.source_id, "record has no publication year")

        ids = PaperIds(
            doi=normalize_doi(work.get("doi")),
            openalex_id=raw.source_id,
            pmid=self._pmid(work),
        )
        authors = self._authors(work)
        location = work.get("primary_location") or work.get("best_oa_location") or {}
        source_block = location.get("source") or {}

        paper = new_paper(
            title=title,
            year=int(year),
            now=raw.fetched_at,
            ids=ids,
            authors=authors,
            abstract=reconstruct_abstract(work.get("abstract_inverted_index")),
            venue=self._venue(work, source_block),
            work_type=self._work_type(work, source_block),
            publication_date=self._publication_date(work),
            open_access=self._open_access(work),
            citations=Citations(
                count=int(work.get("cited_by_count") or 0),
                source=self.name,
                as_of=raw.fetched_at.date(),
            ),
            topics=self._topics(work),
            urls=Urls(landing=location.get("landing_page_url") or work.get("id"), pdf=location.get("pdf_url")),
            is_retracted=bool(work.get("is_retracted")),
            sources=[raw.source_ref()],
        )
        paper.field_provenance = {field: str(self.name) for field in ("title", "venue", "abstract", "topics", "open_access", "citations")}
        return paper

    @staticmethod
    def _pmid(work: dict[str, Any]) -> str | None:
        pmid = (work.get("ids") or {}).get("pmid")
        return pmid.rsplit("/", 1)[-1] if pmid else None

    def _authors(self, work: dict[str, Any]) -> list[PaperAuthor]:
        authors: list[PaperAuthor] = []
        for position, authorship in enumerate(work.get("authorships") or []):
            author = authorship.get("author") or {}
            name = author.get("display_name")
            if not name:
                continue
            affiliations = list(authorship.get("raw_affiliation_strings") or [])
            if not affiliations:
                affiliations = [
                    institution["display_name"]
                    for institution in authorship.get("institutions") or []
                    if institution.get("display_name")
                ]
            authors.append(
                PaperAuthor(
                    name=name,
                    position=position,
                    raw_affiliations=affiliations,
                    orcid=normalize_orcid(author.get("orcid")),
                    openalex_id=short_id(author.get("id")),
                    is_corresponding=bool(authorship.get("is_corresponding")),
                )
            )
        return authors

    @staticmethod
    def _publication_date(work: dict[str, Any]) -> date | None:
        raw = work.get("publication_date")
        try:
            return date.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    @staticmethod
    def _venue(work: dict[str, Any], source_block: dict[str, Any]) -> Venue | None:
        name = source_block.get("display_name")
        if not name:
            return None
        biblio = work.get("biblio") or {}
        first, last = biblio.get("first_page"), biblio.get("last_page")
        pages = f"{first}-{last}" if first and last else (first or None)
        return Venue(
            name=name,
            type=_VENUE_TYPE.get((source_block.get("type") or "").lower(), VenueType.OTHER),
            volume=biblio.get("volume"),
            issue=biblio.get("issue"),
            pages=pages,
            publisher=source_block.get("host_organization_name"),
            issn=list(source_block.get("issn") or []),
        )

    @staticmethod
    def _work_type(work: dict[str, Any], source_block: dict[str, Any]) -> WorkType:
        declared = (work.get("type") or "").lower()
        mapped = _WORK_TYPE.get(declared, WorkType.OTHER)
        # OpenAlex labels many preprints 'article'; the hosting source gives it away.
        if mapped is WorkType.JOURNAL_ARTICLE and (source_block.get("type") or "").lower() == "repository":
            return WorkType.PREPRINT
        return mapped

    @staticmethod
    def _open_access(work: dict[str, Any]) -> OpenAccess:
        block = work.get("open_access") or {}
        best = work.get("best_oa_location") or {}
        return OpenAccess(
            is_oa=bool(block.get("is_oa")),
            status=_OA_STATUS.get((block.get("oa_status") or "").lower(), OAStatus.UNKNOWN),
            oa_url=block.get("oa_url") or best.get("pdf_url"),
            license=best.get("license"),
        )

    def _topics(self, work: dict[str, Any]) -> list[Topic]:
        entries = work.get("topics") or work.get("concepts") or []
        topics: list[Topic] = []
        for entry in entries[:8]:
            label = entry.get("display_name")
            if label:
                topics.append(Topic(label=label, score=entry.get("score"), source=self.name))
        return topics
