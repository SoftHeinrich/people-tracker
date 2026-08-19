"""The classify workflow: five stages from "which papers" to "write the classifications".

    select -> match -> resolve -> gate -> commit

The payload is serializable, so `tracker classify --resume <run_id>` continues an
interrupted run from its snapshot rather than starting over — and because the candidate
list a paper carries was computed in the `match` stage and stored, a resumed run offers
the model the same choices the interrupted one did.

Nothing here writes `papers.jsonl`. A classification is a separate record about a paper,
kept in `data/classifications.jsonl`, joined back by `paper_id`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import Field

from ..config import Settings
from ..models import Paper, Strict
from ..store import PaperStore, append_jsonl, file_lock
from ..workflow.engine import RunContext, Stage, WorkflowEngine
from .gate import apply_gate
from .match import is_rankable, match_paper
from .models import ClassificationRefusal, ClassificationStatus, RankAssignment
from .store import ClassificationStore
from .taxonomy import CoreEntry, Taxonomy, resolve_table_path

WORKFLOW_NAME = "classify"


# --------------------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------------------


class ClassifyItem(Strict):
    """One paper on its way through the workflow.

    The venue is copied out of the record rather than re-read later: the stages after
    `select` never touch the paper store again, so what the model was shown and what the
    gate checked are the same strings, in the snapshot, for good.
    """

    paper_id: str
    title: str
    year: int
    work_type: str
    venue_name: str | None = None
    venue_short: str | None = None
    venue_type: str | None = None
    #: Table entries the rules could not choose between. The only options the model has.
    candidates: list[CoreEntry] = Field(default_factory=list)
    assignment: RankAssignment | None = None
    detail: str = ""


class ClassifyPayload(Strict):
    paper_ids: list[str]
    taxonomy_version: str
    taxonomy_digest: str
    #: Re-classify papers that already carry an assignment from this same table.
    refresh: bool = False
    items: list[ClassifyItem] = Field(default_factory=list)
    #: Papers left alone because they are already classified against this table.
    skipped: list[str] = Field(default_factory=list)
    accepted: list[RankAssignment] = Field(default_factory=list)
    refused: list[ClassificationRefusal] = Field(default_factory=list)

    def needing_a_model(self) -> list[ClassifyItem]:
        return [item for item in self.items if item.assignment is None and item.candidates]


# --------------------------------------------------------------------------------------
# Services
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class ClassifyServices:
    """Everything the stages need that is not part of the payload."""

    settings: Settings
    papers: PaperStore
    classifications: ClassificationStore
    taxonomy: Taxonomy
    matcher: Any = None  # classify.propose.VenueMatcher; injected so tests can stub the LLM

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        taxonomy: Taxonomy | None = None,
        matcher: Any = None,
    ) -> ClassifyServices:
        settings.ensure_dirs()
        return cls(
            settings=settings,
            papers=PaperStore.load(settings.papers_path),
            classifications=ClassificationStore.load(settings.classifications_path),
            taxonomy=taxonomy or Taxonomy.load(resolve_table_path(settings)),
            matcher=matcher,
        )


# --------------------------------------------------------------------------------------
# Stage 1: select
# --------------------------------------------------------------------------------------


def stage_select(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> ClassifyPayload:
    payload.items = []
    payload.skipped = []
    for paper_id in payload.paper_ids:
        paper = services.papers.get(paper_id)
        if paper is None:
            ctx.degrade(f"no stored paper {paper_id!r}")
            continue
        existing = services.classifications.get(paper_id)
        if existing is not None and not payload.refresh and existing.taxonomy_digest == payload.taxonomy_digest:
            # Same paper, same table, same answer. Re-asking a model would only cost
            # money and risk a different verdict for no new evidence.
            payload.skipped.append(paper_id)
            continue
        payload.items.append(_item(paper))
    ctx.count("selected", len(payload.items))
    ctx.count("already_classified", len(payload.skipped))
    return payload


def _item(paper: Paper) -> ClassifyItem:
    return ClassifyItem(
        paper_id=paper.paper_id,
        title=paper.title,
        year=paper.year,
        work_type=str(paper.work_type),
        venue_name=paper.venue.name if paper.venue else None,
        venue_short=paper.venue.short_name if paper.venue else None,
        venue_type=str(paper.venue.type) if paper.venue else None,
    )


# --------------------------------------------------------------------------------------
# Stage 2: match  (rules live in match.py)
# --------------------------------------------------------------------------------------


def stage_match(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> ClassifyPayload:
    for item in payload.items:
        paper = services.papers.get(item.paper_id)
        if paper is None:  # removed between stages; the gate will refuse it
            ctx.degrade(f"paper {item.paper_id!r} disappeared between stages")
            continue
        result = match_paper(paper, services.taxonomy, now=ctx.now, run_id=ctx.run.run_id)
        item.assignment = result.assignment
        item.candidates = result.candidates
        item.detail = result.detail
        if result.assignment is not None:
            ctx.count(f"match:{result.assignment.method}")
        else:
            ctx.count("match:candidates")
    return payload


# --------------------------------------------------------------------------------------
# Stage 3: resolve  (the model, propose.py)
# --------------------------------------------------------------------------------------


def stage_resolve(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> ClassifyPayload:
    from .propose import VenueMatcher

    pending = payload.needing_a_model()
    if not pending:
        return payload

    matcher: VenueMatcher = services.matcher or VenueMatcher(services.settings)
    matcher.resolve(pending, ctx, services.taxonomy)
    return payload


# --------------------------------------------------------------------------------------
# Stage 4: gate  (gate.py)
# --------------------------------------------------------------------------------------


def stage_gate(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> ClassifyPayload:
    apply_gate(payload, ctx, services)
    return payload


# --------------------------------------------------------------------------------------
# Stage 5: commit
# --------------------------------------------------------------------------------------


def stage_commit(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> ClassifyPayload:
    if ctx.dry_run:
        ctx.note(
            f"dry run: would classify {len(payload.accepted)} papers "
            f"and hold {len(payload.refused)}; nothing written"
        )
        _summarize(payload, ctx)
        return payload

    with file_lock(services.settings.classifications_path):
        for assignment in payload.accepted:
            services.classifications.upsert(assignment)
        services.classifications.save()
        if payload.refused:
            append_jsonl(services.settings.classify_quarantine_path, payload.refused)

    ctx.count("committed", len(payload.accepted))
    _summarize(payload, ctx)
    return payload


def _summarize(payload: ClassifyPayload, ctx: RunContext) -> None:
    ranked: dict[str, int] = {}
    for assignment in payload.accepted:
        ranked[str(assignment.rank)] = ranked.get(str(assignment.rank), 0) + 1
    ctx.run.summary.update(
        {
            "classified": len(payload.accepted),
            "held": len(payload.refused),
            "already_classified": len(payload.skipped),
            "taxonomy": payload.taxonomy_version,
            **{f"rank {rank}": count for rank, count in sorted(ranked.items())},
        }
    )


# --------------------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------------------


def build_stages(services: ClassifyServices) -> list[Stage[ClassifyPayload]]:
    def bind(func: Any) -> Any:
        def runner(payload: ClassifyPayload, ctx: RunContext) -> ClassifyPayload:
            return func(payload, ctx, services)

        return runner

    return [
        Stage(name="select", run=bind(stage_select)),
        Stage(name="match", run=bind(stage_match)),
        Stage(name="resolve", run=bind(stage_resolve)),
        Stage(name="gate", run=bind(stage_gate)),
        Stage(name="commit", run=bind(stage_commit)),
    ]


def build_engine(services: ClassifyServices, on_progress=None) -> WorkflowEngine[ClassifyPayload]:
    return WorkflowEngine(
        name=WORKFLOW_NAME,
        stages=build_stages(services),
        settings=services.settings,
        on_progress=on_progress,
    )


def new_payload(
    *,
    papers: Iterable[Paper] | Iterable[str],
    taxonomy: Taxonomy,
    refresh: bool = False,
) -> ClassifyPayload:
    paper_ids = [paper if isinstance(paper, str) else paper.paper_id for paper in papers]
    return ClassifyPayload(
        paper_ids=paper_ids,
        taxonomy_version=taxonomy.version,
        taxonomy_digest=taxonomy.digest,
        refresh=refresh,
    )


def select_papers(
    services: ClassifyServices,
    *,
    researcher_ids: list[str] | None = None,
    group_members: list[str] | None = None,
    since_year: int | None = None,
    until_year: int | None = None,
    conference_only: bool = False,
) -> list[Paper]:
    """The papers a run covers, in a stable order so two runs of one filter agree."""
    wanted = set(researcher_ids or []) | set(group_members or [])
    papers: list[Paper] = []
    for paper in services.papers.all():
        if wanted and not wanted.intersection(paper.tracked_for):
            continue
        if since_year is not None and paper.year < since_year:
            continue
        if until_year is not None and paper.year > until_year:
            continue
        if conference_only and not is_rankable(paper):
            continue
        papers.append(paper)
    return sorted(papers, key=lambda paper: (paper.year, paper.paper_id))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


__all__ = [
    "ClassifyItem",
    "ClassifyPayload",
    "ClassifyServices",
    "ClassificationStatus",
    "build_engine",
    "build_stages",
    "new_payload",
    "select_papers",
]
