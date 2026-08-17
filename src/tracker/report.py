"""Digests and briefs.

Two questions, two shapes. *What showed up since Friday* is `collect` — grouped by
researcher, keyed on when we first saw a record. *What did this person publish in 2025*
is `brief` — keyed on when the work was published, which is a different set of papers
and a different answer.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .models import Paper, Researcher, VerificationStatus
from .store import PaperStore, ResearcherStore

_DURATION = re.compile(r"^(\d+)\s*([dwmy])$", re.IGNORECASE)
_UNIT_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}


def parse_since(value: str) -> datetime:
    """Accept '7d', '2w', '3m', '1y' or an ISO date."""
    match = _DURATION.match(value.strip())
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        return datetime.now(timezone.utc) - timedelta(days=amount * _UNIT_DAYS[unit])
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_day(value: str | None) -> date | None:
    """A window bound: '7d', '2w', '3m', '1y', a year ('2025') or an ISO date."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    if text.isdigit() and len(text) == 4:
        return date(int(text), 1, 1)
    return parse_since(text).date()


def collect(papers: PaperStore, researchers: ResearcherStore, since: datetime) -> dict[str, list[Paper]]:
    """Papers first seen since `since`, newest first, per researcher."""
    grouped: dict[str, list[Paper]] = {}
    for researcher in researchers.all():
        recent = [paper for paper in papers.for_researcher(researcher.researcher_id) if paper.first_seen >= since]
        recent.sort(key=lambda paper: (paper.publication_date or paper.first_seen.date()), reverse=True)
        grouped[researcher.researcher_id] = recent
    return grouped


def render_markdown(
    grouped: dict[str, list[Paper]],
    researchers: ResearcherStore,
    since: datetime,
    *,
    quarantine_count: int = 0,
) -> str:
    total = sum(len(items) for items in grouped.values())
    lines = [
        f"# New publications since {since.date().isoformat()}",
        "",
        f"{total} paper(s) across {sum(1 for items in grouped.values() if items)} researcher(s).",
        "",
    ]
    if quarantine_count:
        lines.append(f"> {quarantine_count} record(s) are in quarantine awaiting review (`tracker quarantine`).")
        lines.append("")

    for researcher_id, papers in grouped.items():
        if not papers:
            continue
        researcher = researchers.get(researcher_id)
        lines.append(f"## {researcher.display_name if researcher else researcher_id}")
        lines.append("")
        for paper in papers:
            lines.append(f"- **{paper.title}**")
            lines.append(f"  - {_venue_line(paper)}")
            lines.append(f"  - {_authors_line(paper)}")
            link = paper.ids.doi and f"https://doi.org/{paper.ids.doi}" or paper.urls.landing
            if link:
                lines.append(f"  - {link}")
            if paper.verification.status != VerificationStatus.AUTO_OK:
                lines.append(f"  - verified: {paper.verification.status} by {paper.verification.checked_by}")
        lines.append("")
    return "\n".join(lines)


def render_json(grouped: dict[str, list[Paper]], since: datetime) -> str:
    payload = {
        "since": since.isoformat(),
        "researchers": {
            researcher_id: [paper.model_dump(mode="json") for paper in papers]
            for researcher_id, papers in grouped.items()
            if papers
        },
    }
    return json.dumps(payload, indent=2)


def _venue_line(paper: Paper) -> str:
    parts: list[str] = []
    if paper.venue:
        parts.append(paper.venue.short_name or paper.venue.name)
    parts.append(str(paper.work_type))
    parts.append(str(paper.publication_date or paper.year))
    if paper.is_retracted:
        parts.append("RETRACTED")
    return " · ".join(parts)


def _authors_line(paper: Paper, limit: int = 6) -> str:
    names = [author.name for author in paper.authors[:limit]]
    if len(paper.authors) > limit:
        names.append(f"+{len(paper.authors) - limit} more")
    return ", ".join(names) or "no authors listed"


# --------------------------------------------------------------------------------------
# Brief: one researcher, one period, or both
# --------------------------------------------------------------------------------------


def in_period(paper: Paper, start: date | None, end: date | None) -> bool:
    """Was this published inside the window?

    Many records carry a year and no day — a DBLP entry, an ORCID work summary. Dropping
    those would quietly understate every window, so a year-only record counts when its
    year overlaps the window at all.
    """
    day = paper.publication_date
    if day is None:
        return (start is None or paper.year >= start.year) and (end is None or paper.year <= end.year)
    return (start is None or day >= start) and (end is None or day <= end)


@dataclass(slots=True)
class Brief:
    """Everything needed to answer a question about one person or one stretch of time."""

    scope: str
    researcher_ids: list[str]
    start: date | None
    end: date | None
    #: Papers published inside the window, newest first.
    papers: list[Paper] = field(default_factory=list)
    #: The scope's whole corpus, so the window has a denominator.
    corpus_size: int = 0
    #: When each researcher in scope was last pulled — a window can be empty simply
    #: because nobody has fetched anything recently, and that is worth saying.
    last_pull: dict[str, datetime | None] = field(default_factory=dict)
    #: Lowercased names of the tracked people themselves, so the coauthor list is about
    #: everyone else. Attribution stamps `tracked_researcher_id`, but only on records that
    #: went through a pull, so the names are the fallback.
    tracked_names: set[str] = field(default_factory=set)

    @property
    def total(self) -> int:
        return len(self.papers)

    @property
    def newly_seen(self) -> int:
        """Of the window's papers, how many this tool first saw inside the same window."""
        if self.start is None:
            return 0
        return sum(1 for paper in self.papers if paper.first_seen.date() >= self.start)

    def by_year(self) -> dict[int, int]:
        return dict(sorted(Counter(paper.year for paper in self.papers).items(), reverse=True))

    def by_work_type(self) -> dict[str, int]:
        return dict(Counter(str(paper.work_type) for paper in self.papers).most_common())

    def by_venue(self, limit: int = 10) -> dict[str, int]:
        venues = Counter(
            (paper.venue.short_name or paper.venue.name) for paper in self.papers if paper.venue
        )
        return dict(venues.most_common(limit))

    def by_source(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for paper in self.papers:
            counts.update(str(source) for source in paper.source_names())
        return dict(counts.most_common())

    def by_verification(self) -> dict[str, int]:
        return dict(Counter(str(paper.verification.status) for paper in self.papers).most_common())

    def collections(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for paper in self.papers:
            counts.update(paper.collections)
        return dict(counts.most_common())

    def coauthors(self, limit: int = 10) -> dict[str, int]:
        """Who this scope wrote with, the tracked people themselves excluded."""
        tracked = set(self.researcher_ids)
        counts: Counter[str] = Counter()
        for paper in self.papers:
            for author in paper.authors:
                if author.tracked_researcher_id in tracked or author.name.strip().lower() in self.tracked_names:
                    continue
                counts[author.name] += 1
        return dict(counts.most_common(limit))

    def open_access(self) -> dict[str, int]:
        return {
            "open": sum(1 for paper in self.papers if paper.open_access.is_oa),
            "closed": sum(1 for paper in self.papers if not paper.open_access.is_oa),
        }

    def citations(self) -> int:
        return sum(paper.citations.count for paper in self.papers)


def build_brief(
    papers: PaperStore,
    researchers: ResearcherStore,
    *,
    researcher_id: str | None = None,
    group: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> Brief:
    """The corpus of one researcher, one group or everyone, narrowed to a window.

    Raises `LookupError` when the scope names nobody — an empty brief for a mistyped id
    reads exactly like an empty brief for a quiet year, and they are not the same thing.
    """
    if researcher_id is not None:
        person = researchers.get(researcher_id)
        if person is None:
            raise LookupError(f"no researcher {researcher_id!r}")
        people = [person]
        scope = researcher_id
    elif group is not None:
        people = [person for person in researchers.all() if group in person.groups]
        if not people:
            raise LookupError(f"no researcher is in group {group!r}")
        scope = f"group:{group}"
    else:
        people = researchers.all()
        scope = "everyone"

    ids = [person.researcher_id for person in people]
    corpus = {
        paper.paper_id: paper
        for person_id in ids
        for paper in papers.for_researcher(person_id)
    }
    selected = [paper for paper in corpus.values() if in_period(paper, start, end)]
    selected.sort(key=lambda paper: (paper.publication_date or date(paper.year, 12, 31)), reverse=True)

    return Brief(
        scope=scope,
        researcher_ids=ids,
        start=start,
        end=end,
        papers=selected,
        corpus_size=len(corpus),
        last_pull={person.researcher_id: person.last_pull_at for person in people},
        tracked_names={
            name.strip().lower()
            for person in people
            for name in (person.display_name, *person.name_variants)
            if name
        },
    )


def render_brief(brief: Brief, researchers: ResearcherStore, *, limit: int = 20) -> str:
    """The terminal form of a brief."""
    window = " to ".join(
        part for part in (brief.start.isoformat() if brief.start else "", brief.end.isoformat() if brief.end else "") if part
    )
    names = ", ".join(
        (researchers.get(rid).display_name if researchers.get(rid) else rid) for rid in brief.researcher_ids[:6]
    )
    if len(brief.researcher_ids) > 6:
        names += f", and {len(brief.researcher_ids) - 6} more"

    lines = [
        f"{brief.scope}  ({names})",
        f"  window: {window or 'everything'}",
        f"  papers: {brief.total} of {brief.corpus_size} tracked" + (f", {brief.newly_seen} first seen in the window" if brief.newly_seen else ""),
    ]
    for label, counts in (
        ("years", brief.by_year()),
        ("types", brief.by_work_type()),
        ("venues", brief.by_venue()),
        ("sources", brief.by_source()),
        ("collections", brief.collections()),
        ("coauthors", brief.coauthors()),
    ):
        if counts:
            lines.append(f"  {label}: " + ", ".join(f"{key} ({value})" for key, value in counts.items()))

    never = [rid for rid, pulled in brief.last_pull.items() if pulled is None]
    if never:
        lines.append(f"  never pulled: {', '.join(never[:6])}")

    if brief.papers:
        lines.append("")
        for paper in brief.papers[:limit]:
            venue = (paper.venue.short_name or paper.venue.name) if paper.venue else "-"
            lines.append(f"  {paper.publication_date or paper.year}  {paper.title}")
            lines.append(f"        {venue} · {paper.work_type} · {paper.verification.status}")
        if len(brief.papers) > limit:
            lines.append(f"  ... and {len(brief.papers) - limit} more")
    return "\n".join(lines)


def summarize_researcher(researcher: Researcher, papers: PaperStore) -> str:
    corpus = papers.for_researcher(researcher.researcher_id)
    years = sorted({paper.year for paper in corpus})
    from .links import missing_ids, profile_links

    lines = [
        f"{researcher.display_name}  [{researcher.researcher_id}]  ({researcher.status})",
        f"  ids: {researcher.ids.model_dump(exclude_none=True)}",
        f"  affiliations: {', '.join(a.name for a in researcher.affiliations) or '-'}",
        f"  papers: {len(corpus)}" + (f" ({years[0]}-{years[-1]})" if years else ""),
        f"  added: {researcher.added_at.date()} from {researcher.added_by_input!r}",
        f"  resolution: {researcher.resolution.method} at {researcher.resolution.confidence:.0%} confidence",
    ]
    if researcher.last_pull_at:
        lines.append(f"  last pull: {researcher.last_pull_at.isoformat(timespec='seconds')}")
    gaps = missing_ids(researcher)
    if gaps:
        lines.append(f"  missing ids: {', '.join(gaps)}  (try: tracker update {researcher.researcher_id} --refresh-ids)")
    for source, url in profile_links(researcher).items():
        lines.append(f"  {source:<16} {url}")
    return "\n".join(lines)
