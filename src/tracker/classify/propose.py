"""Stage 3 — the venue matcher, and the only place a model touches a classification.

The model is asked one question per paper: *which of these table entries is this venue?*
It answers with an index, or with -1 for "none of them". It is never shown a rank and
has no field in which to state one, so a rank can only ever be read off the table entry
the index points at. That is the whole of the model's authority here.

Everything else is enforced in code, and every failure holds the paper back rather than
letting a guess through:

* an index outside the candidate list, a paper addressed twice, a paper not addressed
  at all — quarantined;
* a chosen entry the venue string does not support (`match.supports`) — quarantined,
  because an off-by-one in a batch is exactly what that looks like;
* confidence below the floor — quarantined;
* no model configured, or the provider unreachable — quarantined, never "unknown".

The last one matters: `unknown` is a claim that the table does not list this venue, and
a run without a model has not established that.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import Settings
from ..llm import Completion, LLMClient, LLMUnavailable, Message, build_client, describe
from ..workflow.engine import RunContext
from .match import supports
from .models import ClassificationMethod, ClassificationStatus, RankAssignment
from .taxonomy import CoreRank, Taxonomy

if TYPE_CHECKING:
    from .pipeline import ClassifyItem

MAX_TOKENS = 4096

SYSTEM_PROMPT = """You match the venue of a published paper to a conference in a fixed list.

For each paper you are given its title, year, work type and the venue exactly as the \
bibliographic sources recorded it, plus a numbered list of candidate conferences drawn \
from a ranking table.

Decide, per paper, which candidate is the conference the paper was published at.

Rules you must follow:
- Answer with the candidate's number. If none of the candidates is that conference, \
answer -1. A near miss is not a match: the workshop of a conference, a different \
conference of the same society, and a journal that shares words with a conference title \
are all -1.
- Judge only from the venue string given. Do not use what you remember about where this \
paper was published.
- You are not asked for a rank and cannot state one. The ranking is read from the table.
- Report your confidence honestly. A low-confidence match is held for a human, which is \
the correct outcome when the venue string does not settle it.

Return one answer per paper, addressed by its paper_index, via the report_venue_matches tool."""


class VenueMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paper_index: int
    candidate_index: int  # -1 = none of the candidates
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class VenueMatchBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matches: list[VenueMatch]


MATCH_TOOL: dict[str, Any] = {
    "name": "report_venue_matches",
    "description": "Report which candidate conference each paper's venue is, by index.",
    "input_schema": {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "paper_index": {"type": "integer", "description": "Index of the paper in this batch."},
                        "candidate_index": {
                            "type": "integer",
                            "description": "Index of the candidate conference, or -1 if none of them is this venue.",
                        },
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "reasoning": {"type": "string"},
                    },
                    "required": ["paper_index", "candidate_index", "confidence", "reasoning"],
                },
            }
        },
        "required": ["matches"],
    },
}


class MatcherUnavailable(RuntimeError):
    """The model could not be reached or is not configured."""


#: Provider errors that mean "stop asking" rather than "this one answer was bad".
TRANSPORT_FAILURES = frozenset({"APIConnectionError", "AuthenticationError", "PermissionDeniedError"})


class VenueMatcher:
    """Wraps the model call and the guards around its answer."""

    def __init__(self, settings: Settings, client: LLMClient | None = None) -> None:
        self.settings = settings
        self._client = client

    def client(self) -> LLMClient:
        if self._client is not None:
            return self._client
        try:
            self._client = build_client(self.settings)
        except LLMUnavailable as exc:
            raise MatcherUnavailable(str(exc)) from exc
        return self._client

    # -- entry point ------------------------------------------------------------

    def resolve(self, items: list[ClassifyItem], ctx: RunContext, taxonomy: Taxonomy) -> None:
        batch_size = max(1, self.settings.classify_batch_size)
        for start in range(0, len(items), batch_size):
            batch = items[start : start + batch_size]
            ctx.progress(start + len(batch), len(items), f"batch of {len(batch)}")
            try:
                matches = self._matches_for(batch)
            except MatcherUnavailable as exc:
                ctx.degrade(f"venue matching unavailable: {exc}")
                for item in items[start:]:
                    self._hold(item, f"venue matching unavailable: {exc}", ctx, taxonomy)
                    ctx.count("classify:unavailable")
                return
            except Exception as exc:  # noqa: BLE001 - any model failure holds the batch
                ctx.degrade(f"venue matching failed for a batch of {len(batch)}: {exc}")
                for item in batch:
                    self._hold(item, f"venue matching error: {exc}", ctx, taxonomy)
                    ctx.count("classify:error")
                continue

            answered: set[int] = set()
            for match in matches:
                if not 0 <= match.paper_index < len(batch):
                    ctx.degrade(f"model addressed paper_index {match.paper_index}, outside the batch")
                    continue
                if match.paper_index in answered:
                    ctx.degrade(f"model returned two answers for paper_index {match.paper_index}")
                    continue
                answered.add(match.paper_index)
                self._apply(batch[match.paper_index], match, ctx, taxonomy)

            for index, item in enumerate(batch):
                if index not in answered:
                    self._hold(item, "model returned no answer for this paper", ctx, taxonomy)
                    ctx.count("classify:unanswered")

    # -- model call -------------------------------------------------------------

    def _matches_for(self, batch: list[ClassifyItem]) -> list[VenueMatch]:
        prompt = build_prompt(batch)
        response = self._call(prompt)
        try:
            return self._parse(response)
        except (ValidationError, ValueError) as exc:
            retry = self._call(f"{prompt}\n\nYour previous response was rejected: {exc}\nReturn a valid tool call.")
            return self._parse(retry)

    def _call(self, prompt: str) -> Completion:
        client = self.client()
        try:
            return client.complete(
                system=SYSTEM_PROMPT,
                messages=[Message(role="user", text=prompt)],
                tools=[MATCH_TOOL],
                force_tool=MATCH_TOOL["name"],
                max_tokens=MAX_TOKENS,
            )
        except LLMUnavailable as exc:
            if exc.cause in TRANSPORT_FAILURES:
                raise MatcherUnavailable(str(exc)) from exc
            raise

    @staticmethod
    def _parse(completion: Completion) -> list[VenueMatch]:
        for call in completion.tool_calls:
            if call.name == MATCH_TOOL["name"]:
                return VenueMatchBatch.model_validate(call.arguments).matches
        raise ValueError("response contained no report_venue_matches tool call")

    # -- applying an answer -----------------------------------------------------

    def _apply(self, item: ClassifyItem, match: VenueMatch, ctx: RunContext, taxonomy: Taxonomy) -> None:
        checked_by = self._checked_by()

        if match.candidate_index == -1:
            item.assignment = _assignment(
                item,
                taxonomy,
                rank=CoreRank.UNKNOWN,
                status=ClassificationStatus.UNMATCHED,
                method=ClassificationMethod.NO_MATCH,
                confidence=match.confidence,
                checked_by=checked_by,
                reasoning=match.reasoning,
                ctx=ctx,
            )
            ctx.count("classify:no_match")
            return

        if not 0 <= match.candidate_index < len(item.candidates):
            self._hold(
                item,
                f"model chose candidate {match.candidate_index}, outside the {len(item.candidates)} offered",
                ctx,
                taxonomy,
                confidence=match.confidence,
            )
            ctx.count("classify:bad_index")
            return

        entry = item.candidates[match.candidate_index]
        if not supports(entry, venue_name=item.venue_name, venue_short=item.venue_short):
            self._hold(
                item,
                f"venue {item.venue_name or item.venue_short!r} does not support {entry.label()}",
                ctx,
                taxonomy,
                confidence=match.confidence,
            )
            ctx.count("classify:unsupported")
            return

        if match.confidence < self.settings.classify_confidence_floor:
            self._hold(
                item,
                f"confidence {match.confidence:.2f} below floor {self.settings.classify_confidence_floor:.2f}",
                ctx,
                taxonomy,
                confidence=match.confidence,
            )
            ctx.count("classify:low_confidence")
            return

        # The rank comes off the entry. The model never saw it and could not have set it.
        item.assignment = _assignment(
            item,
            taxonomy,
            rank=entry.rank,
            status=ClassificationStatus.LLM_OK,
            method=ClassificationMethod.LLM_MATCHED,
            entry=entry,
            matched_on=item.venue_name or item.venue_short,
            confidence=match.confidence,
            checked_by=checked_by,
            reasoning=match.reasoning,
            ctx=ctx,
        )
        ctx.count("classify:llm_ok")

    def _hold(
        self,
        item: ClassifyItem,
        reason: str,
        ctx: RunContext,
        taxonomy: Taxonomy,
        *,
        confidence: float = 0.0,
    ) -> None:
        item.assignment = _assignment(
            item,
            taxonomy,
            rank=CoreRank.UNKNOWN,
            status=ClassificationStatus.QUARANTINED,
            method=ClassificationMethod.LLM_MATCHED,
            confidence=confidence,
            checked_by=self._checked_by(),
            reasoning=reason,
            ctx=ctx,
        )

    def _checked_by(self) -> str:
        if self._client is not None:
            return f"{self._client.provider}/{self._client.model}"
        return describe(self.settings)


def _assignment(
    item: ClassifyItem,
    taxonomy: Taxonomy,
    *,
    rank: CoreRank,
    status: ClassificationStatus,
    method: ClassificationMethod,
    ctx: RunContext,
    entry: Any = None,
    matched_on: str | None = None,
    confidence: float = 1.0,
    checked_by: str = "rules",
    reasoning: str | None = None,
) -> RankAssignment:
    return RankAssignment(
        paper_id=item.paper_id,
        rank=rank,
        status=status,
        method=method,
        entry_key=entry.key if entry else None,
        entry_acronym=entry.acronym if entry else None,
        entry_title=entry.title if entry else None,
        edition=entry.edition if entry else None,
        matched_on=matched_on,
        venue_name=item.venue_name,
        confidence=confidence,
        checked_by=checked_by,
        reasoning=reasoning,
        taxonomy_version=taxonomy.version,
        taxonomy_digest=taxonomy.digest,
        run_id=ctx.run.run_id,
        classified_at=ctx.now,
    )


# --------------------------------------------------------------------------------------
# Prompt construction
# --------------------------------------------------------------------------------------


def build_prompt(batch: list[ClassifyItem]) -> str:
    import json

    papers = [
        {
            "paper_index": index,
            "title": item.title,
            "year": item.year,
            "work_type": item.work_type,
            "venue": {"name": item.venue_name, "short_name": item.venue_short, "type": item.venue_type},
            "candidates": [
                # No rank here, on purpose: the model chooses a venue, not a ranking.
                {"candidate_index": position, "acronym": entry.acronym, "title": entry.title}
                for position, entry in enumerate(item.candidates)
            ],
        }
        for index, item in enumerate(batch)
    ]
    return (
        "## Papers to place\n"
        + json.dumps(papers, indent=2, default=str)
        + f"\n\nReturn exactly {len(batch)} answers, one per paper_index."
    )
