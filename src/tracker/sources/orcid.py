"""ORCID adapter.

ORCID is the authoritative statement of identity: when a researcher maintains their
record, the ids and the work list come from the person themselves. What it does not
carry is a full author list — a work summary names the work, not its coauthors.

So this adapter is used for two things: confirming identity during `tracker add`, and
discovering DOIs. The thin records it produces are enriched by Crossref in the same run,
and the pull workflow treats an ORCID record as self-claimed authorship.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Any

from ..models import Paper, PaperIds, SourceName, Urls, Venue, VenueType, WorkType, new_paper
from ..textutil import normalize_arxiv_id, normalize_doi, normalize_orcid
from .base import AuthorCandidate, AuthorProfile, Hints, NormalizationError, RawWork, SourceAdapter

API = "https://pub.orcid.org/v3.0"
HEADERS = {"Accept": "application/json"}

_WORK_TYPE = {
    "journal-article": WorkType.JOURNAL_ARTICLE,
    "conference-paper": WorkType.CONFERENCE_PAPER,
    "preprint": WorkType.PREPRINT,
    "book-chapter": WorkType.CHAPTER,
    "book": WorkType.BOOK,
    "edited-book": WorkType.BOOK,
    "dissertation-thesis": WorkType.THESIS,
    "data-set": WorkType.DATASET,
}


class OrcidAdapter(SourceAdapter):
    name = SourceName.ORCID

    def parse_url(self, url: str) -> str | None:
        if "orcid.org" not in url.lower():
            return None
        return normalize_orcid(url.rstrip("/").rsplit("/", 1)[-1])

    # -- identity ---------------------------------------------------------------

    def search_authors(self, name: str, hints: Hints, limit: int = 10) -> list[AuthorCandidate]:
        query = f'given-and-family-names:"{name}"'
        if hints.affiliation:
            query += f' AND affiliation-org-name:"{hints.affiliation}"'
        payload = self.http.get_json(
            f"{API}/expanded-search",
            params={"q": query, "rows": min(limit, 25)},
            headers=HEADERS,
        )
        return [self._to_candidate(entry) for entry in payload.get("expanded-result") or []]

    def _to_candidate(self, entry: dict[str, Any]) -> AuthorCandidate:
        orcid = normalize_orcid(entry.get("orcid-id"))
        given, family = entry.get("given-names") or "", entry.get("family-names") or ""
        return AuthorCandidate(
            source=self.name,
            author_id=orcid or "",
            display_name=" ".join(part for part in (given, family) if part),
            alternate_names=[name for name in entry.get("other-name") or [] if name],
            affiliations=[name for name in entry.get("institution-name") or [] if name],
            orcid=orcid,
            url=f"https://orcid.org/{orcid}" if orcid else None,
        )

    def fetch_author(self, author_id: str) -> AuthorProfile:
        orcid = normalize_orcid(author_id) or author_id
        payload = self.http.get_json(f"{API}/{orcid}/person", headers=HEADERS)
        name_block = payload.get("name") or {}
        given = (name_block.get("given-names") or {}).get("value") or ""
        family = (name_block.get("family-name") or {}).get("value") or ""
        others = [
            (entry.get("content") or "")
            for entry in ((payload.get("other-names") or {}).get("other-name") or [])
            if entry.get("content")
        ]
        return AuthorProfile(
            source=self.name,
            author_id=orcid,
            display_name=" ".join(part for part in (given, family) if part),
            alternate_names=others,
            affiliations=self._employments(orcid),
            orcid=orcid,
            url=f"https://orcid.org/{orcid}",
        )

    def _employments(self, orcid: str) -> list[str]:
        payload = self.http.get_json(f"{API}/{orcid}/employments", headers=HEADERS)
        names: list[str] = []
        for group in payload.get("affiliation-group") or []:
            for summary in group.get("summaries") or []:
                organization = (summary.get("employment-summary") or {}).get("organization") or {}
                if organization.get("name"):
                    names.append(organization["name"])
        return names

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        orcid = normalize_orcid(author_id) or author_id
        payload = self.http.get_json(f"{API}/{orcid}/works", headers=HEADERS)
        for group in payload.get("group") or []:
            summaries = group.get("work-summary") or []
            if not summaries:
                continue
            summary = summaries[0]  # one group is one work; the rest are duplicate claims
            year = _year(summary)
            if since and year and year < since.year:
                continue
            put_code = summary.get("put-code")
            if put_code is not None:
                yield RawWork(source=self.name, source_id=f"{orcid}:{put_code}", payload=summary)

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        summary = raw.payload
        title = (((summary.get("title") or {}).get("title") or {}).get("value") or "").strip()
        if not title:
            raise NormalizationError(self.name, raw.source_id, "work summary has no title")
        year = _year(summary)
        if not year:
            raise NormalizationError(self.name, raw.source_id, "work summary has no year")

        external = _external_ids(summary)
        journal = ((summary.get("journal-title") or {}) or {}).get("value")
        paper = new_paper(
            title=title,
            year=year,
            now=raw.fetched_at,
            ids=PaperIds(
                doi=normalize_doi(external.get("doi")),
                arxiv_id=normalize_arxiv_id(external.get("arxiv")),
                pmid=external.get("pmid"),
            ),
            # A work summary lists no coauthors: the pull workflow injects the tracked
            # researcher (this is their own claim) and Crossref fills the real list.
            authors=[],
            venue=Venue(name=journal, type=VenueType.OTHER) if journal else None,
            work_type=_WORK_TYPE.get((summary.get("type") or "").lower(), WorkType.OTHER),
            publication_date=_publication_date(summary),
            urls=Urls(landing=(summary.get("url") or {}).get("value")),
            sources=[raw.source_ref()],
        )
        paper.field_provenance = {"title": str(self.name)}
        return paper


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _external_ids(summary: dict[str, Any]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for entry in ((summary.get("external-ids") or {}).get("external-id") or []):
        kind = (entry.get("external-id-type") or "").lower()
        value = entry.get("external-id-value")
        if kind and value and kind not in ids:
            ids[kind] = value
    return ids


def _year(summary: dict[str, Any]) -> int | None:
    value = (((summary.get("publication-date") or {}).get("year") or {}).get("value"))
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _publication_date(summary: dict[str, Any]) -> date | None:
    block = summary.get("publication-date") or {}
    year = _year(summary)
    if not year:
        return None

    def part(key: str, default: int) -> int:
        value = (block.get(key) or {}).get("value")
        try:
            return int(value) if value else default
        except (TypeError, ValueError):
            return default

    try:
        return date(year, part("month", 1), part("day", 1))
    except ValueError:
        return date(year, 1, 1)
