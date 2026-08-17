"""Stage 8 — the gate.

Every record that reaches the store passes through `apply_gate`, and nothing else in the
codebase writes to `papers.jsonl`. The rule is a whitelist, not a blacklist: a record is
committed only if its verification status is one the gate explicitly trusts. A record
that was never verified — because a stage was skipped, a batch errored, the model was
unreachable — falls through to quarantine, which is the safe direction.

The gate also acts on the two structural judgments the verification agent can make:

* `attribution_ok = False` withdraws the tracked researcher from the paper. If nobody is
  left tracking it, the record itself is quarantined rather than committed unattached.
* `duplicate_of` folds the record into the record it duplicates, so the store keeps one
  entry with both sets of provenance instead of two near-identical ones.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..models import Paper, QuarantineRecord, VerificationStatus
from ..workflow.engine import RunContext
from .merge import merge_paper

if TYPE_CHECKING:
    from .pipeline import PullPayload, PullServices

COMMITTABLE = frozenset(
    {
        VerificationStatus.AUTO_OK,
        VerificationStatus.LLM_OK,
        VerificationStatus.LLM_CORRECTED,
        VerificationStatus.HUMAN_OK,
    }
)


def apply_gate(payload: PullPayload, ctx: RunContext, services: PullServices) -> None:
    for paper_id in list(payload.working):
        paper = payload.working.get(paper_id)
        if paper is None:  # folded into a duplicate earlier in this loop
            continue

        if not _attribution_survives(paper, payload, ctx):
            _quarantine(payload, ctx, paper, "verification withdrew the only authorship attribution")
            continue

        if paper.verification.status not in COMMITTABLE:
            reason = paper.verification.reasoning or f"not verified (status {paper.verification.status})"
            _quarantine(payload, ctx, paper, reason)
            continue

        if paper.verification.duplicate_of:
            if _fold_duplicate(paper, payload, ctx, services):
                continue

        ctx.count("gate:accepted")

    ctx.count("gate:quarantined", len(payload.quarantined))


# --------------------------------------------------------------------------------------
# Attribution
# --------------------------------------------------------------------------------------


def _attribution_survives(paper: Paper, payload: PullPayload, ctx: RunContext) -> bool:
    """Drop a rejected authorship claim; report whether anyone still tracks the paper."""
    if paper.verification.attribution_ok is not False:
        return True

    context = payload.context.get(paper.paper_id)
    tracked = list(paper.tracked_for)
    if len(tracked) != 1:
        # The verdict is one boolean for the whole record; with several tracked authors
        # we cannot tell whose claim was rejected, so a human decides.
        ctx.degrade(
            f"{paper.paper_id}: attribution rejected but {len(tracked)} researchers are attached; quarantining"
        )
        return False

    researcher_id = tracked[0]
    paper.tracked_for = []
    for index, author in enumerate(paper.authors):
        if author.tracked_researcher_id == researcher_id:
            paper.authors[index] = author.model_copy(update={"tracked_researcher_id": None})
    if context is not None and researcher_id in context.researcher_ids:
        context.researcher_ids.remove(researcher_id)
    ctx.count("gate:attribution_withdrawn")
    return False


# --------------------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------------------


def _fold_duplicate(paper: Paper, payload: PullPayload, ctx: RunContext, services: PullServices) -> bool:
    """Merge a confirmed duplicate into its target. Returns True if the record was folded."""
    target_id = paper.verification.duplicate_of
    target = payload.working.get(target_id) or services.papers.get(target_id)
    if target is None or target_id == paper.paper_id:
        return False

    outcome = merge_paper(target, paper, now=ctx.now)
    merged = outcome.paper
    merged.verification = paper.verification.model_copy(update={"duplicate_of": None})
    payload.working[target_id] = merged
    payload.working.pop(paper.paper_id, None)
    payload.diff.dropped.append(paper.paper_id)
    ctx.count("gate:duplicates_folded")
    ctx.note(f"{paper.paper_id} folded into {target_id} on the verification agent's verdict")
    return True


# --------------------------------------------------------------------------------------
# Quarantine
# --------------------------------------------------------------------------------------


def _quarantine(payload: PullPayload, ctx: RunContext, paper: Paper, reason: str) -> None:
    context = payload.context.get(paper.paper_id)
    paper.verification = paper.verification.model_copy(
        update={
            "status": VerificationStatus.QUARANTINED,
            "checked_at": paper.verification.checked_at or ctx.now,
            "run_id": paper.verification.run_id or ctx.run.run_id,
        }
    )
    payload.quarantined.append(
        QuarantineRecord(
            paper=paper,
            reason=reason,
            researcher_ids=list(context.researcher_ids) if context else list(paper.tracked_for),
            run_id=ctx.run.run_id,
            quarantined_at=ctx.now,
        )
    )
    payload.working.pop(paper.paper_id, None)
    payload.diff.quarantined.append(paper.paper_id)
