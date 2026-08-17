"""Coverage: which sources know about each paper, and which collections it is tagged in.

This answers a reporting question rather than a bibliographic one. A group that has to
report its output cares less about the paper than about the paper's *record*: is it in
the institutional repository at all, is it tagged to the right programme, does the
curated index list it. A paper that four global indexes know and the institution's own
repository does not is a filing gap, and it is invisible from any single source.

The data is already in the store — `Paper.sources` says which sources contributed and
`Paper.collections` which curated subsets claimed it — so this module only pivots it.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

from .models import Paper, Researcher, SourceName
from .store import PaperStore, ResearcherStore


@dataclass(slots=True)
class Row:
    paper: Paper
    present: dict[SourceName, bool]
    collections: list[str]

    @property
    def missing(self) -> list[SourceName]:
        return [source for source, seen in self.present.items() if not seen]


@dataclass(slots=True)
class ResearcherCoverage:
    researcher: Researcher
    rows: list[Row] = field(default_factory=list)

    def count(self, source: SourceName) -> int:
        return sum(1 for row in self.rows if row.present.get(source))

    def collection_count(self, label: str) -> int:
        return sum(1 for row in self.rows if label in row.collections)

    def missing_from(self, source: SourceName) -> list[Row]:
        return [row for row in self.rows if not row.present.get(source)]


def collect(
    papers: PaperStore,
    researchers: ResearcherStore,
    *,
    sources: list[SourceName] | None = None,
    group: str | None = None,
    since_year: int | None = None,
) -> list[ResearcherCoverage]:
    people = [r for r in researchers.all() if group is None or group in r.groups]
    tracked_sources = sources or _sources_in_use(papers, people)

    coverage: list[ResearcherCoverage] = []
    for researcher in people:
        entry = ResearcherCoverage(researcher=researcher)
        for paper in papers.for_researcher(researcher.researcher_id):
            if since_year and paper.year < since_year:
                continue
            seen = paper.source_names()
            entry.rows.append(
                Row(
                    paper=paper,
                    present={source: source in seen for source in tracked_sources},
                    collections=list(paper.collections),
                )
            )
        entry.rows.sort(key=lambda row: (-row.paper.year, row.paper.title))
        coverage.append(entry)
    return coverage


def _sources_in_use(papers: PaperStore, people: list[Researcher]) -> list[SourceName]:
    """Only report on sources that could plausibly have the paper.

    Listing every adapter would mark, say, KITopen as "missing" for a group that has no
    KITopen ids at all, which is noise rather than a finding.
    """
    configured = {source for person in people for source in person.ids.as_mapping()}
    configured.add(SourceName.CROSSREF)  # reached through DOIs, not through an author id
    seen = {ref.source for person in people for paper in papers.for_researcher(person.researcher_id) for ref in paper.sources}
    return [source for source in SourceName if source in configured or source in seen]


def all_collections(coverage: list[ResearcherCoverage]) -> list[str]:
    return sorted({label for entry in coverage for row in entry.rows for label in row.collections})


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------


def render_summary(coverage: list[ResearcherCoverage], sources: list[SourceName], collections: list[str]) -> str:
    """One line per researcher: how many of their papers each source and tag covers."""
    header = ["researcher", "papers", *(str(s) for s in sources), *collections]
    widths = [max(len(header[0]), *(len(e.researcher.researcher_id) for e in coverage))] if coverage else [len(header[0])]
    widths += [max(len(column), 6) for column in header[1:]]

    lines = [_row(header, widths)]
    lines.append(_row(["-" * width for width in widths], widths))
    for entry in coverage:
        cells = [entry.researcher.researcher_id, str(len(entry.rows))]
        cells += [str(entry.count(source)) for source in sources]
        cells += [str(entry.collection_count(label)) for label in collections]
        lines.append(_row(cells, widths))

    totals = ["TOTAL", str(sum(len(e.rows) for e in coverage))]
    totals += [str(sum(e.count(source) for e in coverage)) for source in sources]
    totals += [str(sum(e.collection_count(label) for e in coverage)) for label in collections]
    lines.append(_row(totals, widths))
    return "\n".join(lines)


def _row(cells: list[str], widths: list[int]) -> str:
    return "  ".join(cell.ljust(width) for cell, width in zip(cells, widths))


def render_gaps(coverage: list[ResearcherCoverage], source: SourceName, limit: int = 20) -> str:
    """The actionable half: papers a given source does not have."""
    lines: list[str] = []
    for entry in coverage:
        missing = entry.missing_from(source)
        if not missing:
            continue
        lines.append(f"{entry.researcher.display_name} [{entry.researcher.researcher_id}] — {len(missing)} missing from {source}")
        for row in missing[:limit]:
            doi = row.paper.ids.doi or row.paper.ids.arxiv_id or "no id"
            lines.append(f"    {row.paper.year}  {row.paper.title[:80]}  ({doi})")
        if len(missing) > limit:
            lines.append(f"    ... and {len(missing) - limit} more")
        lines.append("")
    return "\n".join(lines) or f"Nothing is missing from {source}."


def render_csv(coverage: list[ResearcherCoverage], sources: list[SourceName], collections: list[str]) -> str:
    """One row per (researcher, paper), for a spreadsheet."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["researcher", "year", "title", "doi", "venue", "work_type", "verification", *(str(s) for s in sources), *collections]
    )
    for entry in coverage:
        for row in entry.rows:
            paper = row.paper
            writer.writerow(
                [
                    entry.researcher.researcher_id,
                    paper.year,
                    paper.title,
                    paper.ids.doi or "",
                    (paper.venue.short_name or paper.venue.name) if paper.venue else "",
                    str(paper.work_type),
                    str(paper.verification.status),
                    *(("yes" if row.present.get(source) else "no") for source in sources),
                    *(("yes" if label in row.collections else "no") for label in collections),
                ]
            )
    return buffer.getvalue()
