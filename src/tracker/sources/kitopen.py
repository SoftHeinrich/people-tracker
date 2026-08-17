"""KITopen adapter — an institutional repository, and the general CSL-JSON path.

Institutional repositories matter for two reasons the global indexes cannot cover:

* **Completeness.** They hold theses, reports, workshop papers and German-language work
  that never gets a DOI and so never appears in Crossref or OpenAlex.
* **Reporting.** They carry the tags an institution actually reports on — a topic
  tagging, a funding programme. Whether a paper is tagged there is a question about the
  institution's records, not about the paper, and only the repository can answer it.

KITopen (`publikationen.bibliothek.kit.edu`) answers `format=csl_json`, so the record
shape here is plain CSL-JSON. `parse_csl_json` is deliberately kept independent of KIT:
any other repository that speaks CSL-JSON needs a subclass that supplies its own query,
not a second parser.

The endpoint and its parameters were learned from the KiKIT bibliography generator
(https://github.com/wadoon/kikit-bibliography); the implementation here is our own.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..models import (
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
from ..textutil import normalize_doi
from .base import AuthorCandidate, AuthorProfile, Hints, NormalizationError, RawWork, SourceAdapter

API = "https://publikationen.bibliothek.kit.edu/publikationslisten/get.php"
RECORD_URL = "https://publikationen.bibliothek.kit.edu/{kit_id}"

# KIT's own organisation id, the first half of the contributor filter.
KIT_ORGANISATION = "1000.105"

# CSL types -> ours.
_WORK_TYPE = {
    "article-journal": WorkType.JOURNAL_ARTICLE,
    "article": WorkType.JOURNAL_ARTICLE,
    "paper-conference": WorkType.CONFERENCE_PAPER,
    "chapter": WorkType.CHAPTER,
    "book": WorkType.CHAPTER,
    "thesis": WorkType.THESIS,
    "dataset": WorkType.DATASET,
    "report": WorkType.OTHER,
    "speech": WorkType.OTHER,
    "motion_picture": WorkType.OTHER,
}

_VENUE_TYPE = {
    "article-journal": VenueType.JOURNAL,
    "article": VenueType.JOURNAL,
    "paper-conference": VenueType.CONFERENCE,
    "chapter": VenueType.BOOK,
    "book": VenueType.BOOK,
}


@dataclass(frozen=True, slots=True)
class Collection:
    """A tagged subset of the repository, fetched as its own query.

    `label` is what lands in `Paper.collections`; `params` is what narrows the query.
    A different institution defines different ones — nothing here is hardcoded into the
    workflow.
    """

    label: str
    params: dict[str, str]


# The two subsets the KiKIT bibliography reports on: papers tagged as belonging to the
# KiKIT topic, and papers assigned to any PoF programme.
KIKIT_TAGS = (
    "11784.105OR11825.105OR11785.105OR11786.105OR11829.105OR11889.105OR11938.105OR11980.105OR11965.105OR12196.105"
)
DEFAULT_COLLECTIONS = (
    Collection(label="kikit", params={"kit_tagging": KIKIT_TAGS}),
    Collection(label="pof-programme", params={"programnumber": "is_not_empty"}),
)


class KitopenAdapter(SourceAdapter):
    name = SourceName.KITOPEN
    # KITopen has no public author-search endpoint: a person id comes from the KIT
    # publication list UI, or from a curated list such as the KiKIT one.
    supports_author_search = False

    #: Override in a subclass to report on a different institution's tagging.
    collections: tuple[Collection, ...] = DEFAULT_COLLECTIONS
    organisation: str = KIT_ORGANISATION

    def parse_url(self, url: str) -> str | None:
        return None

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        """All works for a person id, annotated with the collections they appear in.

        Each collection is one extra query for the same person, and membership is decided
        by comparing record ids — the repository does not report the tags inline.
        """
        records = self._query(author_id, since)
        if not records:
            return

        memberships: dict[str, list[str]] = {}
        for collection in self.collections:
            try:
                tagged = self._query(author_id, since, extra=collection.params)
            except Exception:  # noqa: BLE001 - a missing subset must not cost us the works
                continue
            for record in tagged:
                kit_id = record.get("kit-publication-id")
                if kit_id:
                    memberships.setdefault(str(kit_id), []).append(collection.label)

        for record in records:
            kit_id = record.get("kit-publication-id")
            if not kit_id:
                continue
            record["_collections"] = memberships.get(str(kit_id), [])
            yield RawWork(source=self.name, source_id=str(kit_id), payload=record)

    def _query(self, author_id: str, since: date | None, extra: dict[str, str] | None = None) -> list[dict[str, Any]]:
        payload = {
            "referencing": "all",
            "external_publications": "all",
            "lang": "en",
            "format": "csl_json",
            "consider_suborganizations": "true",
            "consider_online_advance_publication_date": "true",
            "contributors": f'[[["{self.organisation}"],["{author_id}"]]]',
            **(extra or {}),
        }
        if since:
            payload["year"] = f"{since.year}-"
        result = self.http.post_json(API, data=payload)
        return result if isinstance(result, list) else []

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        paper = parse_csl_json(raw, source=self.name)
        if paper is None:
            return None
        paper.ids.kitopen_id = raw.source_id
        paper.urls.landing = paper.urls.landing or RECORD_URL.format(kit_id=raw.source_id)
        paper.collections = [f"{self.name}:{label}" for label in raw.payload.get("_collections", [])]
        return paper


# --------------------------------------------------------------------------------------
# CSL-JSON
# --------------------------------------------------------------------------------------


def parse_csl_json(raw: RawWork, *, source: SourceName) -> Paper | None:
    """Turn one CSL-JSON record into a `Paper`.

    CSL-JSON is the interchange format of reference managers and repositories, so this
    is the cheapest way to add any further repository that can export it.
    """
    record = raw.payload
    title = (record.get("title") or "").strip()
    if not title:
        raise NormalizationError(source, raw.source_id, "record has no title")

    published = _issued(record)
    if published is None:
        raise NormalizationError(source, raw.source_id, "record has no issue date")

    csl_type = (record.get("type") or "").lower()
    paper = new_paper(
        title=title,
        year=published.year,
        now=raw.fetched_at,
        ids=PaperIds(doi=normalize_doi(record.get("DOI"))),
        authors=_authors(record),
        abstract=(record.get("abstract") or "").strip() or None,
        venue=_venue(record, csl_type),
        work_type=_WORK_TYPE.get(csl_type, WorkType.OTHER),
        publication_date=published,
        topics=[Topic(label=keyword, source=source) for keyword in _keywords(record)[:8]],
        urls=Urls(landing=record.get("URL")),
        sources=[raw.source_ref()],
    )
    paper.field_provenance = {field: str(source) for field in ("title", "venue", "work_type", "authors")}
    return paper


def _issued(record: dict[str, Any]) -> date | None:
    parts = (record.get("issued") or {}).get("date-parts") or []
    if not parts or not parts[0]:
        return None
    fragment = [str(value) for value in parts[0]] + ["1", "1"]
    try:
        return date(int(fragment[0]), int(fragment[1]), int(fragment[2]))
    except (TypeError, ValueError):
        try:
            return date(int(fragment[0]), 1, 1)
        except (TypeError, ValueError):
            return None


def _authors(record: dict[str, Any]) -> list[PaperAuthor]:
    authors: list[PaperAuthor] = []
    for position, entry in enumerate(record.get("author") or []):
        name = entry.get("literal") or " ".join(part for part in (entry.get("given"), entry.get("family")) if part)
        if not name:
            continue
        authors.append(PaperAuthor(name=name.strip(), position=position))
    return authors


def _venue(record: dict[str, Any], csl_type: str) -> Venue | None:
    name = record.get("container-title") or record.get("event") or record.get("collection-title")
    if not name:
        return None
    issn = record.get("ISSN")
    return Venue(
        name=str(name).strip(),
        short_name=record.get("container-title-short"),
        type=_VENUE_TYPE.get(csl_type, VenueType.OTHER),
        volume=_as_text(record.get("volume")),
        issue=_as_text(record.get("issue")),
        pages=_as_text(record.get("page")),
        publisher=record.get("publisher"),
        issn=[issn] if isinstance(issn, str) else list(issn or []),
    )


def _keywords(record: dict[str, Any]) -> list[str]:
    keywords = record.get("keyword")
    if isinstance(keywords, str):
        return [part.strip() for part in keywords.split(",") if part.strip()]
    return [str(keyword).strip() for keyword in keywords or [] if str(keyword).strip()]


def _as_text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None
