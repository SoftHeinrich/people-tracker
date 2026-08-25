"""Reading classifications back out: the distribution, the papers behind it, and drift.

This is a reporting sideline, like `coverage` — a command, not a tool. It joins
`papers.jsonl` to `classifications.jsonl` on `paper_id` and never writes either.

`recheck` is the half worth having: it re-derives every stored assignment from the table
in force now, which turns "this paper is A*" from something the store asserts into
something the store can be asked to prove.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from ..models import Paper
from .gate import verify_assignment
from .models import RankAssignment
from .pipeline import ClassifyServices
from .store import ClassificationStore
from .taxonomy import RANK_ORDER, CoreRank

#: What a paper with no stored assignment counts as in a distribution. Distinct from
#: `unknown` (looked up, not in the table) and `not-applicable` (not a conference paper).
UNCLASSIFIED = "unclassified"


@dataclass(slots=True)
class RankRow:
    paper: Paper
    assignment: RankAssignment | None

    @property
    def rank(self) -> str:
        return str(self.assignment.rank) if self.assignment else UNCLASSIFIED

    @property
    def venue(self) -> str:
        if self.paper.venue is None:
            return ""
        return self.paper.venue.short_name or self.paper.venue.name or ""


def rows_from(classifications: ClassificationStore, papers: list[Paper]) -> list[RankRow]:
    """The join, on `paper_id`. Kept separate from `rows_for` because the read-only web
    surface holds a classification store and no `ClassifyServices` — it never classifies,
    so it has no taxonomy loaded and no model to load one for."""
    return [RankRow(paper=paper, assignment=classifications.get(paper.paper_id)) for paper in papers]


def rows_for(services: ClassifyServices, papers: list[Paper]) -> list[RankRow]:
    return rows_from(services.classifications, papers)


def distribution(rows: list[RankRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.rank] = counts.get(row.rank, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: rank_order(item[0])))


def rank_order(rank: str) -> int:
    try:
        return RANK_ORDER[CoreRank(rank)]
    except ValueError:
        return len(RANK_ORDER)


def render_table(rows: list[RankRow]) -> str:
    lines = [f"{'rank':<16} {'year':<6} {'venue':<18} title"]
    for row in sorted(rows, key=lambda item: (rank_order(item.rank), -item.paper.year)):
        lines.append(f"{row.rank:<16} {row.paper.year:<6} {row.venue[:18]:<18} {row.paper.title[:60]}")
    return "\n".join(lines)


def render_csv(rows: list[RankRow]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["paper_id", "rank", "method", "entry", "edition", "year", "venue", "title", "taxonomy"])
    for row in sorted(rows, key=lambda item: (rank_order(item.rank), -item.paper.year)):
        assignment = row.assignment
        writer.writerow(
            [
                row.paper.paper_id,
                row.rank,
                str(assignment.method) if assignment else "",
                assignment.entry_key or "" if assignment else "",
                assignment.edition or "" if assignment else "",
                row.paper.year,
                row.venue,
                row.paper.title,
                assignment.taxonomy_version if assignment else "",
            ]
        )
    return buffer.getvalue()


def render_markdown(rows: list[RankRow]) -> str:
    counts = distribution(rows)
    lines = ["| rank | papers |", "|---|---|"]
    lines += [f"| {rank} | {count} |" for rank, count in counts.items()]
    lines.append("")
    lines.append("| rank | year | venue | title |")
    lines.append("|---|---|---|---|")
    for row in sorted(rows, key=lambda item: (rank_order(item.rank), -item.paper.year)):
        title = row.paper.title.replace("|", "\\|")
        lines.append(f"| {row.rank} | {row.paper.year} | {row.venue} | {title} |")
    return "\n".join(lines)


def explain(services: ClassifyServices, paper_id: str) -> str:
    """Everything the store knows about one classification, including whether it holds."""
    paper = services.papers.get(paper_id)
    assignment = services.classifications.get(paper_id)
    if paper is None and assignment is None:
        return f"no paper and no classification for {paper_id!r}"
    lines: list[str] = [paper_id]
    if paper is not None:
        venue = paper.venue
        lines.append(f"  title:    {paper.title}")
        lines.append(f"  venue:    {(venue.name if venue else None) or '-'}  ({(venue.short_name if venue else None) or '-'})")
        lines.append(f"  type:     {paper.work_type} / {venue.type if venue else '-'}")
    if assignment is None:
        lines.append("  rank:     unclassified — run: tracker classify")
        return "\n".join(lines)
    lines += [
        f"  rank:     {assignment.rank}",
        f"  status:   {assignment.status} by {assignment.method}",
        f"  entry:    {assignment.entry_key or '-'}  {assignment.entry_title or ''}",
        f"  matched:  {assignment.matched_on or '-'}",
        f"  by:       {assignment.checked_by} (confidence {assignment.confidence:.2f})",
        f"  table:    {assignment.taxonomy_version} ({assignment.taxonomy_digest[:8]})",
        f"  run:      {assignment.run_id or '-'} at {assignment.classified_at.isoformat(timespec='seconds')}",
    ]
    if assignment.reasoning:
        lines.append(f"  reason:   {assignment.reasoning}")
    problem = verify_assignment(assignment, services.taxonomy)
    lines.append(f"  recheck:  {'holds against ' + services.taxonomy.version if problem is None else problem}")
    return "\n".join(lines)


def recheck(services: ClassifyServices) -> list[tuple[RankAssignment, str]]:
    """Every stored assignment that the current table no longer supports."""
    problems: list[tuple[RankAssignment, str]] = []
    for assignment in services.classifications.all():
        problem = verify_assignment(assignment, services.taxonomy)
        if problem is not None:
            problems.append((assignment, problem))
    return problems
