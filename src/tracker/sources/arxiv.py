"""arXiv adapter.

The fastest signal in CS, physics and adjacent fields — a paper shows up here months
before any DOI exists. The catch is that arXiv has no author entities: the query is a
name string, so every hit is a *candidate* authorship, never a confirmed one. This
adapter therefore never claims attribution; the pull workflow marks arXiv matches as
name-only, the flag rules pick that up, and the verification agent decides.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from xml.etree import ElementTree

from ..models import (
    OAStatus,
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
from ..textutil import normalize_arxiv_id, normalize_doi
from .base import NormalizationError, RawWork, SourceAdapter

API = "https://export.arxiv.org/api/query"
PAGE_SIZE = 100
MIN_INTERVAL = 3.0  # arXiv asks for one request every three seconds

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}

_AUTHOR_PAGE = re.compile(r"arxiv\.org/a/([A-Za-z0-9_.\-]+)")
_CONFERENCE_COMMENT = re.compile(
    r"\b(accepted|to appear|published|camera[- ]ready|proceedings)\b.{0,60}?"
    r"\b(neurips|nips|icml|iclr|cvpr|iccv|eccv|aaai|ijcai|acl|emnlp|naacl|kdd|sigir|www|chi|"
    r"osdi|sosp|nsdi|usenix|ccs|oakland|ndss|focs|stoc|soda|workshop|conference|symposium)\b",
    re.IGNORECASE,
)


def author_query(name: str) -> str:
    """The `au:` term to store for a researcher.

    The full display name gives far better recall than arXiv's own `Lastname_I` index
    form, which only matches authors whose records use exactly that spelling.
    """
    cleaned = " ".join(name.replace(",", " ").split())
    return cleaned or name


class ArxivAdapter(SourceAdapter):
    name = SourceName.ARXIV
    # arXiv has no author entities to search, only name strings; identity resolution
    # uses the other sources and stores the resulting name query.
    supports_author_search = False
    disambiguated_author_ids = False

    def parse_url(self, url: str) -> str | None:
        match = _AUTHOR_PAGE.search(url)
        return match.group(1) if match else None

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        """`author_id` is a name query such as 'Bengio_Y', not a stable identifier."""
        start = 0
        while True:
            body = self.http.get_text(
                API,
                params={
                    "search_query": f'au:"{author_id}"',
                    "start": start,
                    "max_results": PAGE_SIZE,
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                },
                min_interval=MIN_INTERVAL,
            )
            entries = _parse_feed(body)
            if not entries:
                return
            for entry in entries:
                published = _parse_timestamp(entry.get("published"))
                if since and published and published < since:
                    return  # feed is newest-first, so everything after this is older too
                arxiv_id = normalize_arxiv_id(entry.get("id"))
                if arxiv_id:
                    yield RawWork(source=self.name, source_id=arxiv_id, payload=entry)
            if len(entries) < PAGE_SIZE:
                return
            start += PAGE_SIZE

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        entry = raw.payload
        title = " ".join((entry.get("title") or "").split())
        if not title:
            raise NormalizationError(self.name, raw.source_id, "entry has no title")
        published = _parse_timestamp(entry.get("published"))
        if published is None:
            raise NormalizationError(self.name, raw.source_id, "entry has no publication date")

        journal_ref = entry.get("journal_ref")
        comment = entry.get("comment") or ""
        paper = new_paper(
            title=title,
            year=published.year,
            now=raw.fetched_at,
            ids=PaperIds(arxiv_id=raw.source_id, doi=normalize_doi(entry.get("doi"))),
            authors=[
                PaperAuthor(
                    name=author["name"],
                    position=position,
                    raw_affiliations=[author["affiliation"]] if author.get("affiliation") else [],
                )
                for position, author in enumerate(entry.get("authors") or [])
                if author.get("name")
            ],
            abstract=" ".join((entry.get("summary") or "").split()) or None,
            venue=_venue(journal_ref, comment),
            work_type=WorkType.PREPRINT,
            publication_date=published,
            open_access=OpenAccess(is_oa=True, status=OAStatus.GREEN, oa_url=entry.get("pdf_url")),
            topics=[Topic(label=category, source=SourceName.ARXIV) for category in (entry.get("categories") or [])[:8]],
            urls=Urls(landing=entry.get("id"), pdf=entry.get("pdf_url")),
            sources=[raw.source_ref()],
        )
        paper.field_provenance = {field: str(self.name) for field in ("title", "abstract", "topics", "open_access")}
        if journal_ref:
            paper.field_provenance["venue"] = str(self.name)
        return paper


# --------------------------------------------------------------------------------------
# Feed parsing
# --------------------------------------------------------------------------------------


def _parse_feed(body: str) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise NormalizationError(SourceName.ARXIV, "feed", f"malformed Atom feed: {exc}") from exc

    entries: list[dict[str, Any]] = []
    for element in root.findall("atom:entry", NS):
        entry: dict[str, Any] = {
            "id": _text(element, "atom:id"),
            "title": _text(element, "atom:title"),
            "summary": _text(element, "atom:summary"),
            "published": _text(element, "atom:published"),
            "updated": _text(element, "atom:updated"),
            "doi": _text(element, "arxiv:doi"),
            "journal_ref": _text(element, "arxiv:journal_ref"),
            "comment": _text(element, "arxiv:comment"),
            "authors": [
                {
                    "name": _text(author, "atom:name"),
                    "affiliation": _text(author, "arxiv:affiliation"),
                }
                for author in element.findall("atom:author", NS)
            ],
            "categories": [
                category.attrib["term"] for category in element.findall("atom:category", NS) if category.attrib.get("term")
            ],
        }
        for link in element.findall("atom:link", NS):
            if link.attrib.get("title") == "pdf":
                entry["pdf_url"] = link.attrib.get("href")
        entries.append(entry)
    return entries


def _text(element: ElementTree.Element, path: str) -> str | None:
    found = element.find(path, NS)
    return found.text.strip() if found is not None and found.text else None


def _parse_timestamp(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _venue(journal_ref: str | None, comment: str) -> Venue | None:
    """arXiv states a venue only in free text, so this stays deliberately shallow.

    A `journal_ref` is an explicit claim and is kept. A comment ("Accepted at ACL 2025")
    is only a hint: recording it as a venue would put a sentence where a venue name
    belongs and make every published preprint look like a source disagreement. Crossref
    or DBLP supplies the real venue during the same run.
    """
    if journal_ref:
        return Venue(name=journal_ref.strip(), type=VenueType.OTHER)
    return Venue(name="arXiv", type=VenueType.PREPRINT_SERVER)
