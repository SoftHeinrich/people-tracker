"""Stage 4 — the gate.

Same rule as the pull gate, for the same reason: a whitelist, not a blacklist. An
assignment is written only if its status is one the gate explicitly trusts, so anything
that was never really decided — a model that was unreachable, a batch that errored, an
item no stage got to — falls through to `data/classify_quarantine.jsonl` instead of
becoming a rank somebody later reports to a funding body.

Beyond the whitelist the gate re-derives the answer. `verify_assignment` looks the named
table entry up and checks that the rank on the assignment is the rank the table states.
Nothing is trusted to have stayed true between the stage that set it and the stage that
writes it, and the same function serves `tracker ranks --recheck`, which asks the same
question of the stored file months later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .models import ClassificationRefusal, ClassificationStatus, RankAssignment
from .taxonomy import CORE_TIERS, CoreRank, Taxonomy
from ..workflow.engine import RunContext

if TYPE_CHECKING:
    from .pipeline import ClassifyPayload, ClassifyServices

COMMITTABLE = frozenset(
    {
        ClassificationStatus.RULE_OK,
        ClassificationStatus.LLM_OK,
        ClassificationStatus.NOT_APPLICABLE,
        ClassificationStatus.UNMATCHED,
        ClassificationStatus.HUMAN_OK,
    }
)

#: Statuses that must name the table entry their rank came from. `not-applicable` and
#: `unmatched` must not: they are statements about the lookup, not about a venue.
ENTRY_REQUIRED = frozenset(
    {ClassificationStatus.RULE_OK, ClassificationStatus.LLM_OK, ClassificationStatus.HUMAN_OK}
)


def verify_assignment(assignment: RankAssignment, taxonomy: Taxonomy, *, require_digest: bool = False) -> str | None:
    """Re-derive an assignment from the table. Returns the problem, or None if it holds."""
    status = assignment.status

    if status in ENTRY_REQUIRED:
        if not assignment.entry_key:
            return f"status {status} names no table entry to read a rank from"
        entry = taxonomy.get(assignment.entry_key)
        if entry is None:
            return f"table {taxonomy.version} holds no entry {assignment.entry_key!r}"
        if entry.rank != assignment.rank:
            return f"{assignment.entry_key} is {entry.rank} in {taxonomy.version}, the assignment says {assignment.rank}"
        if assignment.rank not in CORE_TIERS:
            return f"{assignment.rank} is not a rank a table may state"
    elif assignment.entry_key:
        return f"status {status} must not name a table entry, but names {assignment.entry_key!r}"
    elif status == ClassificationStatus.NOT_APPLICABLE and assignment.rank is not CoreRank.NOT_APPLICABLE:
        return f"status {status} carries rank {assignment.rank}"
    elif status == ClassificationStatus.UNMATCHED and assignment.rank is not CoreRank.UNKNOWN:
        return f"status {status} carries rank {assignment.rank}"

    if require_digest and assignment.taxonomy_digest != taxonomy.digest:
        return (
            f"assignment was made against table {assignment.taxonomy_version} "
            f"({assignment.taxonomy_digest[:8]}), the run holds {taxonomy.version} ({taxonomy.digest[:8]})"
        )
    return None


def apply_gate(payload: ClassifyPayload, ctx: RunContext, services: ClassifyServices) -> None:
    # A retried or resumed stage must produce the same two lists it would have produced
    # the first time, not append a second copy to them.
    payload.accepted = []
    payload.refused = []

    for item in payload.items:
        assignment = item.assignment
        if assignment is None:
            _refuse(payload, ctx, item, None, "no stage produced a classification for this paper")
            continue

        if assignment.status not in COMMITTABLE:
            _refuse(payload, ctx, item, assignment, assignment.reasoning or f"status {assignment.status}")
            continue

        problem = verify_assignment(assignment, services.taxonomy, require_digest=True)
        if problem is not None:
            _refuse(payload, ctx, item, assignment, f"failed the gate's re-derivation: {problem}")
            continue

        payload.accepted.append(assignment)
        ctx.count("gate:accepted")
        ctx.count(f"rank:{assignment.rank}")

    ctx.count("gate:refused", len(payload.refused))


def _refuse(
    payload: ClassifyPayload,
    ctx: RunContext,
    item,
    assignment: RankAssignment | None,
    reason: str,
) -> None:
    if assignment is not None:
        assignment = assignment.model_copy(update={"status": ClassificationStatus.QUARANTINED})
    payload.refused.append(
        ClassificationRefusal(
            paper_id=item.paper_id,
            title=item.title,
            venue=item.venue_name or item.venue_short,
            reason=reason,
            attempted=assignment,
            run_id=ctx.run.run_id,
            refused_at=ctx.now,
        )
    )
