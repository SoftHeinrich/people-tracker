"""DBLP adapter.

DBLP is curated by hand for computer science, which buys two things nothing else offers:
stable author pids that already separate homonyms ("Wei Zhang 0001"), and clean
conference identities with their real acronyms. Its `short_name` is the best available,
so it ranks above OpenAlex for venue fields.

Coverage stops at computer science; outside it this adapter simply returns nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date
from typing import Any
from xml.etree import ElementTree

from ..models import (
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
from ..textutil import strip_homonym_marker, normalize_doi
from .base import AuthorCandidate, AuthorProfile, Hints, NormalizationError, RawWork, SourceAdapter

SEARCH_API = "https://dblp.org/search/author/api"
PERSON_URL = "https://dblp.org/pid/{pid}.xml"
# DBLP answers a burst of requests by resetting the connection rather than sending 429,
# so it gets a much wider spacing than the default.
MIN_INTERVAL = 2.5

# A pid is two segments: a numeric bucket ('51/1757') or a letter one ('r/RalfReussner').
# Matching only the numeric form silently truncated the letter form to its second half,
# which is a different — usually nonexistent — person.
_PID = re.compile(r"dblp\.org/pid/([0-9]+/[A-Za-z0-9\-.]+|[a-z]/[A-Za-z0-9\-.]+)")
_DOI_URL = re.compile(r"doi\.org/(.+)$", re.IGNORECASE)

# DBLP element name -> our work type.
_ENTRY_TYPE = {
    "article": WorkType.JOURNAL_ARTICLE,
    "inproceedings": WorkType.CONFERENCE_PAPER,
    "incollection": WorkType.CHAPTER,
    "phdthesis": WorkType.THESIS,
    "mastersthesis": WorkType.THESIS,
    "proceedings": WorkType.OTHER,
    "book": WorkType.BOOK,
}

PREPRINT_JOURNALS = {"corr", "arxiv"}


class DblpAdapter(SourceAdapter):
    name = SourceName.DBLP

    def parse_url(self, url: str) -> str | None:
        match = _PID.search(url)
        return match.group(1) if match else None

    # -- identity ---------------------------------------------------------------

    def search_authors(self, name: str, hints: Hints, limit: int = 10) -> list[AuthorCandidate]:
        payload = self.http.get_json(
            SEARCH_API, params={"q": name, "format": "json", "h": min(limit, 30)}, min_interval=MIN_INTERVAL
        )
        hits = ((payload.get("result") or {}).get("hits") or {}).get("hit") or []
        return [self._to_candidate(hit.get("info") or {}) for hit in hits]

    def _to_candidate(self, info: dict[str, Any]) -> AuthorCandidate:
        url = info.get("url") or ""
        listed = info.get("author") or ""
        return AuthorCandidate(
            source=self.name,
            author_id=self.parse_url(url) or url.rstrip("/").rsplit("/", 1)[-1],
            display_name=strip_homonym_marker(listed),
            # The marker is kept as a variant: it is how DBLP itself writes the name.
            alternate_names=sorted({*_aliases(info), listed} - {strip_homonym_marker(listed)}),
            affiliations=_notes(info, "affiliation"),
            url=url,
        )

    def fetch_author(self, author_id: str) -> AuthorProfile:
        root = self._person(author_id)
        person = root.find("person")
        names = [element.text for element in (person.findall("author") if person is not None else []) if element.text]
        primary = strip_homonym_marker(names[0]) if names else ""
        return AuthorProfile(
            source=self.name,
            author_id=author_id,
            display_name=primary,
            alternate_names=sorted({*names[1:], *names[:1]} - {primary}),
            affiliations=[
                note.text
                for note in (person.findall("note") if person is not None else [])
                if note.attrib.get("type") == "affiliation" and note.text
            ],
            works_count=len(root.findall("r")),
            url=f"https://dblp.org/pid/{author_id}",
        )

    def attach_samples(self, candidate: AuthorCandidate) -> None:
        """Recent titles, coauthors and DOIs for a pid.

        This is what makes a DBLP-seeded identity matchable elsewhere. Without it a
        cluster built from a curated list of pids carries no evidence at all, and every
        other source has to be matched on name and affiliation — which is guessing.
        DBLP states the DOI for most entries, and two shared DOIs settle an identity.
        """
        if not candidate.author_id:
            return
        titles: list[str] = []
        coauthors: dict[str, int] = {}
        dois: list[str] = []
        for wrapper in self._person(candidate.author_id).findall("r"):
            for entry in list(wrapper):
                payload = _entry_to_dict(entry)
                title = (payload.get("title") or "").strip().rstrip(".")
                if title and title not in titles:
                    titles.append(title)
                doi = _doi(payload)
                if doi and doi not in dois:
                    dois.append(doi)
                for name in payload.get("authors") or []:
                    clean = strip_homonym_marker(name)
                    if clean != candidate.display_name:
                        coauthors[clean] = coauthors.get(clean, 0) + 1
        candidate.top_titles = titles[:10]
        candidate.sample_dois = dois[:20]
        candidate.top_coauthors = [name for name, _ in sorted(coauthors.items(), key=lambda item: -item[1])[:12]]

    def _person(self, pid: str) -> ElementTree.Element:
        body = self.http.get_text(PERSON_URL.format(pid=pid), min_interval=MIN_INTERVAL)
        try:
            return ElementTree.fromstring(body)
        except ElementTree.ParseError as exc:
            raise NormalizationError(self.name, pid, f"malformed person record: {exc}") from exc

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        root = self._person(author_id)
        for wrapper in root.findall("r"):
            for entry in list(wrapper):
                payload = _entry_to_dict(entry)
                year = payload.get("year")
                if since and year and int(year) < since.year:
                    continue
                key = payload.get("key")
                if key:
                    yield RawWork(source=self.name, source_id=key, payload=payload)

    # -- normalization ----------------------------------------------------------

    def normalize(self, raw: RawWork) -> Paper | None:
        entry = raw.payload
        kind = entry.get("_type", "")
        if kind == "proceedings":
            return None  # an edited volume, not a paper
        title = (entry.get("title") or "").strip().rstrip(".")
        if not title:
            raise NormalizationError(self.name, raw.source_id, "entry has no title")
        year = entry.get("year")
        if not year:
            raise NormalizationError(self.name, raw.source_id, "entry has no year")

        venue = _venue(entry, kind)
        is_preprint = (entry.get("journal") or "").lower() in PREPRINT_JOURNALS
        paper = new_paper(
            title=title,
            year=int(year),
            now=raw.fetched_at,
            ids=PaperIds(doi=_doi(entry), dblp_key=raw.source_id, arxiv_id=_arxiv_id(entry)),
            authors=[
                PaperAuthor(name=name, position=position)
                for position, name in enumerate(entry.get("authors") or [])
            ],
            venue=venue,
            work_type=WorkType.PREPRINT if is_preprint else _ENTRY_TYPE.get(kind, WorkType.OTHER),
            urls=Urls(landing=entry.get("url")),
            sources=[raw.source_ref()],
        )
        paper.field_provenance = {field: str(self.name) for field in ("title", "venue", "work_type", "authors")}
        return paper


# --------------------------------------------------------------------------------------
# XML helpers
# --------------------------------------------------------------------------------------


def _element_text(element: ElementTree.Element) -> str:
    """All text in an element, including text inside inline markup.

    DBLP writes math and formatting as child elements — `<title>Computing L<sub>&#8734;
    </sub> Hausdorff Distances</title>`. Reading `.text` stops at the first child and
    silently truncates the title to 'Computing L', which then becomes a different dedupe
    key from the same paper as seen by any other source.
    """
    return "".join(element.itertext())


def _entry_to_dict(entry: ElementTree.Element) -> dict[str, Any]:
    payload: dict[str, Any] = {"_type": entry.tag, "key": entry.attrib.get("key")}
    authors: list[str] = []
    ee: list[str] = []
    for child in entry:
        text = _element_text(child).strip()
        if child.tag == "author" and text:
            authors.append(text)
        elif child.tag == "ee" and text:
            ee.append(text)
        elif text:
            payload[child.tag] = text
    payload["authors"] = authors
    payload["ee"] = ee
    return payload


def _doi(entry: dict[str, Any]) -> str | None:
    for link in entry.get("ee") or []:
        match = _DOI_URL.search(link)
        if match:
            return normalize_doi(match.group(1))
    return None


def _arxiv_id(entry: dict[str, Any]) -> str | None:
    from ..textutil import normalize_arxiv_id

    if (entry.get("journal") or "").lower() in PREPRINT_JOURNALS:
        # DBLP stores CoRR volumes as 'abs/2401.01234'.
        return normalize_arxiv_id(entry.get("volume") or "")
    for link in entry.get("ee") or []:
        if "arxiv.org" in link.lower():
            return normalize_arxiv_id(link)
    return None


def _venue(entry: dict[str, Any], kind: str) -> Venue | None:
    name = entry.get("journal") or entry.get("booktitle")
    if not name:
        return None
    if kind == "inproceedings":
        venue_type = VenueType.CONFERENCE
    elif kind == "article":
        venue_type = VenueType.PREPRINT_SERVER if name.lower() in PREPRINT_JOURNALS else VenueType.JOURNAL
    else:
        venue_type = VenueType.OTHER
    return Venue(
        name=name,
        # For conferences DBLP's booktitle *is* the acronym (e.g. 'NeurIPS').
        short_name=name if venue_type is VenueType.CONFERENCE else None,
        type=venue_type,
        volume=entry.get("volume"),
        issue=entry.get("number"),
        pages=entry.get("pages"),
        publisher=entry.get("publisher"),
    )


def _aliases(info: dict[str, Any]) -> list[str]:
    aliases = (info.get("aliases") or {}).get("alias")
    if not aliases:
        return []
    return aliases if isinstance(aliases, list) else [aliases]


def _notes(info: dict[str, Any], note_type: str) -> list[str]:
    notes = (info.get("notes") or {}).get("note")
    if not notes:
        return []
    entries = notes if isinstance(notes, list) else [notes]
    return [note.get("text") for note in entries if note.get("@type") == note_type and note.get("text")]
