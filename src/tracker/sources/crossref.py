"""Crossref adapter — the DOI enricher.

Crossref is not queried by author: its author search is weak and its author records are
not entities. It is used the other way round — every DOI the other sources produce is
looked up here, because for a registered DOI Crossref is the publisher's own record of
venue, volume, pages, publisher and type. Those fields therefore rank first in the merge
precedence, and the verification agent is not allowed to overrule them.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ..models import (
    OpenAccess,
    Paper,
    PaperAuthor,
    PaperIds,
    SourceName,
    Urls,
    Venue,
    VenueType,
    WorkType,
    new_paper,
)
from ..textutil import normalize_doi, normalize_orcid
from .base import NormalizationError, RawWork, SourceAdapter
from .http import HttpError

API = "https://api.crossref.org/works"

_JATS_TAG = re.compile(r"<[^>]+>")

_WORK_TYPE = {
    "journal-article": WorkType.JOURNAL_ARTICLE,
    "proceedings-article": WorkType.CONFERENCE_PAPER,
    "posted-content": WorkType.PREPRINT,
    "book-chapter": WorkType.CHAPTER,
    "book": WorkType.BOOK,
    "monograph": WorkType.BOOK,
    "edited-book": WorkType.BOOK,
    "reference-book": WorkType.BOOK,
    "dissertation": WorkType.THESIS,
    "dataset": WorkType.DATASET,
    "report": WorkType.OTHER,
}


class CrossrefAdapter(SourceAdapter):
    name = SourceName.CROSSREF
    supports_author_search = False
    supports_works = False  # no author-driven listing; see `fetch_by_doi`

    def parse_url(self, url: str) -> str | None:
        return None

    # -- enrichment -------------------------------------------------------------

    def fetch_by_doi(self, doi: str) -> RawWork | None:
        """Look up one DOI. Returns None when Crossref does not know it (404)."""
        normalized = normalize_doi(doi)
        if not normalized:
            return None
        params = {"mailto": self.http.settings.contact_email} if self.http.settings.contact_email else {}
        try:
            payload = self.http.get_json(f"{API}/{normalized}", params=params)
        except HttpError as exc:
            if exc.status in (404, 400):
                return None
            raise
        message = payload.get("message")
        if not message:
            return None
        return RawWork(source=self.name, source_id=normalized, payload=message)

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        work = raw.payload
        title = _first(work.get("title"))
        if not title:
            raise NormalizationError(self.name, raw.source_id, "record has no title")

        published = _date_parts(work)
        year = published.year if published else _fallback_year(work)
        if not year:
            raise NormalizationError(self.name, raw.source_id, "record has no publication year")

        authors = _authors(work)
        paper = new_paper(
            title=title.strip(),
            year=year,
            now=raw.fetched_at,
            ids=PaperIds(doi=normalize_doi(work.get("DOI")) or raw.source_id),
            authors=authors,
            abstract=_abstract(work),
            venue=_venue(work),
            work_type=_work_type(work),
            publication_date=published,
            open_access=OpenAccess(license=_license(work)),
            urls=Urls(landing=work.get("URL"), pdf=_pdf_link(work)),
            is_retracted=_is_retracted(work),
            sources=[raw.source_ref()],
        )
        paper.field_provenance = {
            field: str(self.name)
            for field in ("title", "venue", "work_type", "publication_date", "year", "authors", "is_retracted")
        }
        return paper


# --------------------------------------------------------------------------------------
# Field extraction
# --------------------------------------------------------------------------------------


def _first(value: Any) -> str | None:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _date_parts(work: dict[str, Any]) -> date | None:
    for key in ("published-print", "published-online", "published", "issued", "created"):
        parts = (work.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            fragment = list(parts[0]) + [1, 1]
            try:
                return date(int(fragment[0]), int(fragment[1]), int(fragment[2]))
            except (TypeError, ValueError):
                continue
    return None


def _fallback_year(work: dict[str, Any]) -> int | None:
    for key in ("published-print", "published-online", "issued", "created"):
        parts = (work.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            return int(parts[0][0])
    return None


def _authors(work: dict[str, Any]) -> list[PaperAuthor]:
    authors: list[PaperAuthor] = []
    for position, entry in enumerate(work.get("author") or []):
        given, family = entry.get("given"), entry.get("family")
        name = entry.get("name") or " ".join(part for part in (given, family) if part)
        if not name:
            continue
        authors.append(
            PaperAuthor(
                name=name.strip(),
                position=position,
                raw_affiliations=[a["name"] for a in entry.get("affiliation") or [] if a.get("name")],
                orcid=normalize_orcid(entry.get("ORCID")),
                is_corresponding=entry.get("sequence") == "first" and bool(entry.get("authenticated-orcid")),
            )
        )
    return authors


def _abstract(work: dict[str, Any]) -> str | None:
    raw = work.get("abstract")
    if not raw:
        return None
    return _JATS_TAG.sub(" ", raw).replace("&amp;", "&").strip() or None


def _venue(work: dict[str, Any]) -> Venue | None:
    name = _first(work.get("container-title")) or (work.get("event") or {}).get("name")
    if not name:
        return None
    event = work.get("event") or {}
    return Venue(
        name=name.strip(),
        short_name=_first(work.get("short-container-title")) or event.get("acronym"),
        type=_venue_type(work),
        volume=work.get("volume"),
        issue=work.get("issue"),
        pages=work.get("page"),
        publisher=work.get("publisher"),
        issn=[issn for issn in work.get("ISSN") or [] if issn],
    )


def _venue_type(work: dict[str, Any]) -> VenueType:
    kind = (work.get("type") or "").lower()
    if kind == "proceedings-article" or work.get("event"):
        return VenueType.CONFERENCE
    if kind == "posted-content":
        return VenueType.PREPRINT_SERVER
    if kind in ("book-chapter", "book", "monograph"):
        return VenueType.BOOK
    if work.get("container-title"):
        return VenueType.JOURNAL
    return VenueType.OTHER


def _work_type(work: dict[str, Any]) -> WorkType:
    kind = (work.get("type") or "").lower()
    if kind == "posted-content" and (work.get("subtype") or "").lower() != "preprint":
        return WorkType.OTHER
    return _WORK_TYPE.get(kind, WorkType.OTHER)


def _license(work: dict[str, Any]) -> str | None:
    licenses = work.get("license") or []
    return licenses[0].get("URL") if licenses and licenses[0].get("URL") else None


def _pdf_link(work: dict[str, Any]) -> str | None:
    for link in work.get("link") or []:
        if link.get("content-type") == "application/pdf" and link.get("URL"):
            return link["URL"]
    return None


def _is_retracted(work: dict[str, Any]) -> bool:
    """`updated-by` carries the retraction notice; `update-to` means *this* is the notice."""
    return any((update.get("type") or "").lower() == "retraction" for update in work.get("updated-by") or [])
