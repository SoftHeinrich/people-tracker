"""Adapter registry: the single place that knows which sources exist."""

from __future__ import annotations

from ..models import SourceName
from .arxiv import ArxivAdapter
from .base import SourceAdapter
from .crossref import CrossrefAdapter
from .dblp import DblpAdapter
from .http import HttpClient
from .kitopen import KitopenAdapter
from .openalex import OpenAlexAdapter
from .orcid import OrcidAdapter
from .semanticscholar import SemanticScholarAdapter

ADAPTERS: dict[SourceName, type[SourceAdapter]] = {
    SourceName.OPENALEX: OpenAlexAdapter,
    SourceName.CROSSREF: CrossrefAdapter,
    SourceName.SEMANTIC_SCHOLAR: SemanticScholarAdapter,
    SourceName.ARXIV: ArxivAdapter,
    SourceName.DBLP: DblpAdapter,
    SourceName.ORCID: OrcidAdapter,
    SourceName.KITOPEN: KitopenAdapter,
}

# Sources that can be searched for author identities during `tracker add`.
IDENTITY_SOURCES = (
    SourceName.OPENALEX,
    SourceName.SEMANTIC_SCHOLAR,
    SourceName.DBLP,
    SourceName.ORCID,
)


def adapter_for(source: SourceName, http: HttpClient) -> SourceAdapter:
    try:
        return ADAPTERS[source](http)
    except KeyError:
        raise UnknownSource(source) from None


def all_adapters(http: HttpClient) -> dict[SourceName, SourceAdapter]:
    return {name: cls(http) for name, cls in ADAPTERS.items()}


class UnknownSource(KeyError):
    def __init__(self, source: SourceName) -> None:
        super().__init__(f"no adapter registered for source {source!r}")
        self.source = source
