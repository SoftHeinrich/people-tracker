"""Shared fixtures: an isolated data dir, record builders, a fake source, a fake model.

Nothing in the test suite touches the network or a model provider. The fake adapter
below produces the same shape a real adapter does, so the workflow can be exercised
end to end offline; `StubLLM` speaks the provider-neutral `llm.LLMClient` protocol, so
the same stub serves the chat loop, the verifier and the identity ranker regardless of
which provider is driving in production.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timezone
from typing import Any

import pytest

from tracker.config import Settings, load_settings
from tracker.llm import Completion, Message, ToolCall
from tracker.models import (
    Citations,
    Paper,
    PaperAuthor,
    PaperIds,
    Researcher,
    ResearcherIds,
    Resolution,
    ResolutionMethod,
    SourceName,
    Urls,
    Venue,
    VenueType,
    WorkType,
    new_paper,
)
from tracker.sources.base import NormalizationError, RawWork, SourceAdapter

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)

_ENV_VARS = (
    "TRACKER_DATA_DIR",
    "TRACKER_CONTACT_EMAIL",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OAI_KEY",
    "TRACKER_LLM_PROVIDER",
    "TRACKER_OPENAI_SERVICE_TIER",
    "S2_API_KEY",
    "TRACKER_MODEL",
    "TRACKER_VERIFY_BATCH",
    "TRACKER_VERIFY_FLOOR",
    "TRACKER_CURSOR_OVERLAP_DAYS",
    "TRACKER_RUN_RETENTION_DAYS",
    "TRACKER_CACHE_TTL_DAYS",
    "TRACKER_WEB_DIST",
)


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path / "data"))
    # Never the repository's own built frontend: whether `web/dist` happens to exist on
    # this machine must not decide what a test sees.
    monkeypatch.setenv("TRACKER_WEB_DIST", str(tmp_path / "web-dist"))
    resolved = load_settings()
    resolved.ensure_dirs()
    return resolved


class StubLLM:
    """Stands in for any provider: canned completions, and a record of what was asked."""

    provider = "stub"
    model = "stub-model"

    def __init__(self, *responses: Completion | Exception) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        force_tool: str | None = None,
        max_tokens: int = 4096,
    ) -> Completion:
        self.calls.append(
            {"system": system, "messages": list(messages), "tools": tools, "force_tool": force_tool}
        )
        if not self.responses:
            raise AssertionError("stub client ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def says(text: str) -> Completion:
    """A plain prose answer."""
    return Completion(text=text)


def calls_tool(name: str, arguments: dict[str, Any], *, call_id: str = "call_1", text: str = "") -> Completion:
    return Completion(text=text, tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


def make_paper(
    title: str = "A Structured Approach to Things",
    *,
    year: int = 2025,
    source: SourceName = SourceName.OPENALEX,
    doi: str | None = None,
    arxiv_id: str | None = None,
    authors: list[str] | None = None,
    venue: str | None = "Journal of Testing",
    venue_type: VenueType = VenueType.JOURNAL,
    work_type: WorkType = WorkType.JOURNAL_ARTICLE,
    tracked_for: list[str] | None = None,
    now: datetime = NOW,
    orcids: dict[str, str] | None = None,
) -> Paper:
    names = authors if authors is not None else ["Jane Zhang", "Ada Lovelace"]
    orcids = orcids or {}
    paper = new_paper(
        title=title,
        year=year,
        now=now,
        ids=PaperIds(doi=doi, arxiv_id=arxiv_id),
        authors=[
            PaperAuthor(name=name, position=index, orcid=orcids.get(name))
            for index, name in enumerate(names)
        ],
        venue=Venue(name=venue, type=venue_type) if venue else None,
        work_type=work_type,
        publication_date=date(year, 6, 1),
        citations=Citations(count=3, source=source, as_of=now.date()),
        urls=Urls(landing="https://example.org/paper"),
        sources=[RawWork(source=source, source_id=f"{source}-{abs(hash(title)) % 10000}", payload={"title": title}, fetched_at=now).source_ref()],
    )
    paper.tracked_for = list(tracked_for or [])
    paper.field_provenance = {field: str(source) for field in ("title", "venue", "work_type", "authors")}
    return paper


def make_researcher(
    researcher_id: str = "jane-zhang-kit",
    *,
    display_name: str = "Jane Zhang",
    openalex: str | None = "A123",
    orcid: str | None = None,
    arxiv_query: str | None = None,
    fields: list[str] | None = None,
) -> Researcher:
    return Researcher(
        researcher_id=researcher_id,
        display_name=display_name,
        ids=ResearcherIds(openalex=openalex, orcid=orcid, arxiv_author_query=arxiv_query),
        fields=fields or ["machine learning"],
        added_at=NOW,
        added_by_input=display_name,
        resolution=Resolution(method=ResolutionMethod.MANUAL, confidence=1.0),
    )


class FakeAdapter(SourceAdapter):
    """A source that returns whatever the test hands it."""

    def __init__(
        self,
        source: SourceName,
        records: dict[str, list[dict[str, Any]]] | None = None,
        *,
        error: Exception | None = None,
        disambiguated: bool = True,
    ) -> None:
        super().__init__(http=None)
        self.name = source
        self.disambiguated_author_ids = disambiguated
        self.records = records or {}
        self.error = error
        self.calls: list[tuple[str, date | None]] = []

    def parse_url(self, url: str) -> str | None:
        return None

    def fetch_works(self, author_id: str, since: date | None = None) -> Iterator[RawWork]:
        self.calls.append((author_id, since))
        if self.error is not None:
            raise self.error
        for record in self.records.get(author_id, []):
            yield RawWork(source=self.name, source_id=record["id"], payload=record, fetched_at=NOW)

    def normalize(self, raw: RawWork) -> Paper | None:
        record = raw.payload
        if record.get("broken"):
            raise NormalizationError(self.name, raw.source_id, "deliberately malformed record")
        if record.get("skip"):
            return None
        paper = make_paper(
            record["title"],
            year=record.get("year", 2025),
            source=self.name,
            doi=record.get("doi"),
            arxiv_id=record.get("arxiv_id"),
            authors=record.get("authors"),
            venue=record.get("venue", "Journal of Testing"),
            venue_type=record.get("venue_type", VenueType.JOURNAL),
            work_type=record.get("work_type", WorkType.JOURNAL_ARTICLE),
            orcids=record.get("orcids"),
        )
        paper.sources = [raw.source_ref()]
        return paper


def record(
    identifier: str,
    title: str,
    **extra: Any,
) -> dict[str, Any]:
    return {"id": identifier, "title": title, **extra}
