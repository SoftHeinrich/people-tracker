"""The adapter contract every source implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from ..models import Paper, SourceName, SourceRef
from ..textutil import stable_hash


@dataclass(slots=True)
class Hints:
    """What the user told us about the person, used to narrow an author search."""

    affiliation: str | None = None
    fields: list[str] = field(default_factory=list)
    orcid: str | None = None
    homepage: str | None = None

    def as_text(self) -> str:
        parts = []
        if self.affiliation:
            parts.append(f"affiliation: {self.affiliation}")
        if self.fields:
            parts.append("fields: " + ", ".join(self.fields))
        if self.orcid:
            parts.append(f"orcid: {self.orcid}")
        return "; ".join(parts)


@dataclass(slots=True)
class AuthorCandidate:
    """A possible match for a searched name, with the evidence needed to judge it."""

    source: SourceName
    author_id: str
    display_name: str
    alternate_names: list[str] = field(default_factory=list)
    affiliations: list[str] = field(default_factory=list)
    orcid: str | None = None
    works_count: int | None = None
    cited_by_count: int | None = None
    h_index: int | None = None
    first_year: int | None = None
    last_year: int | None = None
    top_titles: list[str] = field(default_factory=list)
    top_coauthors: list[str] = field(default_factory=list)
    sample_dois: list[str] = field(default_factory=list)
    url: str | None = None

    def evidence_lines(self) -> list[str]:
        lines = [f"{self.source}: {self.display_name} ({self.author_id})"]
        if self.affiliations:
            lines.append("  affiliations: " + "; ".join(self.affiliations[:3]))
        if self.works_count is not None:
            lines.append(f"  works: {self.works_count}, cited {self.cited_by_count or 0}")
        if self.first_year or self.last_year:
            # Derived from the sampled recent works, not the full career span.
            lines.append(f"  recent activity: {self.first_year or '?'}-{self.last_year or '?'}")
        if self.top_titles:
            lines.extend(f"  - {title}" for title in self.top_titles[:5])
        if self.top_coauthors:
            lines.append("  coauthors: " + ", ".join(self.top_coauthors[:8]))
        return lines


@dataclass(slots=True)
class AuthorProfile:
    """A confirmed author entity at one source."""

    source: SourceName
    author_id: str
    display_name: str
    alternate_names: list[str] = field(default_factory=list)
    affiliations: list[str] = field(default_factory=list)
    orcid: str | None = None
    works_count: int | None = None
    url: str | None = None
    external_ids: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class RawWork:
    """An unparsed record straight from a source, kept for provenance and re-normalization."""

    source: SourceName
    source_id: str
    payload: dict[str, Any]
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def hash(self) -> str:
        import json

        return stable_hash(json.dumps(self.payload, sort_keys=True, default=str))

    def source_ref(self) -> SourceRef:
        return SourceRef(
            source=self.source,
            source_id=self.source_id,
            fetched_at=self.fetched_at,
            raw_hash=self.hash(),
        )


class SourceAdapter(ABC):
    """One bibliographic API.

    Adapters do network IO and shape conversion, nothing else: no dedupe, no merging,
    no attribution decisions. Those belong to the pull workflow, which sees every
    source at once.
    """

    name: SourceName
    supports_author_search: bool = True
    supports_works: bool = True
    # True when `fetch_works` is driven by an author identifier the source itself has
    # disambiguated (OpenAlex author, ORCID, DBLP pid, S2 author). False when the "id" is
    # really a name query, as on arXiv — those hits are candidate authorships only.
    disambiguated_author_ids: bool = True

    def __init__(self, http: Any) -> None:
        self.http = http

    # -- identity ---------------------------------------------------------------

    @abstractmethod
    def parse_url(self, url: str) -> str | None:
        """Extract this source's native author id from a URL, or None if not ours."""

    def search_authors(self, name: str, hints: Hints, limit: int = 10) -> list[AuthorCandidate]:
        raise NotImplementedError(f"{self.name} does not support author search")

    def fetch_author(self, author_id: str) -> AuthorProfile:
        raise NotImplementedError(f"{self.name} does not support author lookup")

    def attach_samples(self, candidate: AuthorCandidate) -> None:
        """Fill in recent titles, coauthors and sample DOIs for a candidate.

        These are what identity resolution matches on across sources, so a source that
        can supply them cheaply should. Default: nothing to add.
        """
        return None

    # -- works ------------------------------------------------------------------

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        raise NotImplementedError(f"{self.name} does not support fetching works")

    @abstractmethod
    def normalize(self, raw: RawWork) -> Paper | None:
        """Convert a raw record into a canonical `Paper`, or None to drop it.

        Returning None is for records that are not publications at all (an index page,
        an empty stub). Anything malformed should raise, so the workflow can quarantine
        it rather than lose it silently.
        """


class NormalizationError(ValueError):
    """Raised when a raw record cannot be turned into a `Paper`."""

    def __init__(self, source: SourceName, source_id: str, reason: str) -> None:
        super().__init__(f"{source}:{source_id}: {reason}")
        self.source = source
        self.source_id = source_id
        self.reason = reason
