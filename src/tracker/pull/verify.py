"""Stage 7 — the paper verification agent.

Only flagged records reach this stage. For each one the agent sees the merged record,
the flags that fired, the per-source variants that produced it, and a profile of the
tracked researcher, and must return one structured verdict per paper.

What the agent may and may not do is enforced here, in code, not in the prompt:

* it can only address papers that are in the batch;
* `duplicate_of` must name a record we actually hold;
* corrections are restricted to `CORRECTABLE_FIELDS` — classification, not identity.
  Title, DOI, author names and abstract cannot be rewritten by the model;
* a field that Crossref supplied for a DOI record is off limits entirely;
* `correct` with no corrections is downgraded to `uncertain`.

If anything about a response is unusable, the affected papers are quarantined. Failure
never means "let it through".
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..config import Settings
from ..llm import Completion, LLMClient, LLMUnavailable, Message, build_client, describe
from ..models import (
    Correction,
    Flag,
    FlagCode,
    FlagSeverity,
    Paper,
    Verification,
    VerificationStatus,
    VenueType,
    WorkType,
)
from ..store import read_json, write_json
from ..textutil import stable_hash
from ..workflow.engine import RunContext

if TYPE_CHECKING:
    from .pipeline import PullPayload, PullServices

MAX_TOKENS = 8192

# The only fields the model is allowed to change. Everything else is bibliographic
# identity and stays exactly as the sources reported it.
CORRECTABLE_FIELDS = frozenset({"work_type", "venue.type", "venue.short_name", "year", "is_retracted", "drop_author"})

# Fields we refuse to let the model touch once Crossref has spoken for the DOI.
DOI_LOCKED_FIELDS = frozenset({"year", "venue.type", "venue.short_name", "work_type", "is_retracted"})

SYSTEM_PROMPT = """You audit bibliographic records for a researcher publication tracker.

For each paper you are given: the merged record, the deterministic flags that could not \
be resolved by rules, the raw per-source variants, and a profile of the tracked \
researcher the paper is attributed to.

Decide, per paper:
- is this paper really authored by the tracked researcher (not a namesake)?
- is it a duplicate of another record listed under "already stored"?
- are the flagged fields right, and can you correct them from the evidence shown?

Rules you must follow:
- Judge only from the evidence given. Never invent a DOI, title, venue or author.
- You may correct only these fields: work_type, venue.type, venue.short_name, year, \
is_retracted, drop_author. Anything else you must report in your reasoning instead.
- work_type must be one of: {work_types}. venue.type must be one of: {venue_types}. \
A value outside these lists is not a correction we can apply, so say it in your reasoning.
- Use "uncertain" whenever the evidence does not settle the question. Uncertain records \
are reviewed by a human, which is the correct outcome when you cannot tell. Do not guess \
to be helpful.
- Prefer "reject" over "accept" when the authorship evidence is thin: a shared surname \
with no shared coauthor, no matching affiliation and an unrelated field is a namesake.

Return one verdict per paper, addressed by its paper_index, via the report_verdicts tool."""\
.format(
    work_types=", ".join(str(value) for value in WorkType),
    venue_types=", ".join(str(value) for value in VenueType),
)


# --------------------------------------------------------------------------------------
# Verdict schema
# --------------------------------------------------------------------------------------


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paper_index: int
    verdict: Literal["accept", "reject", "correct", "uncertain"]
    confidence: float = Field(ge=0.0, le=1.0)
    is_by_tracked_researcher: bool
    duplicate_of: str | None = None
    corrections: dict[str, str] = Field(default_factory=dict)
    reasoning: str

    @field_validator("corrections")
    @classmethod
    def _known_fields_only(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - CORRECTABLE_FIELDS
        if unknown:
            raise ValueError(f"corrections may only touch {sorted(CORRECTABLE_FIELDS)}; got {sorted(unknown)}")
        return value


class VerdictBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdicts: list[Verdict]


VERDICT_TOOL: dict[str, Any] = {
    "name": "report_verdicts",
    "description": "Report one verdict per paper in the batch.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "paper_index": {"type": "integer", "description": "Index of the paper in this batch."},
                        "verdict": {"type": "string", "enum": ["accept", "reject", "correct", "uncertain"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "is_by_tracked_researcher": {"type": "boolean"},
                        "duplicate_of": {
                            "type": ["string", "null"],
                            "description": "paper_id of an already stored record this duplicates, or null.",
                        },
                        "corrections": {
                            "type": "object",
                            "description": (
                                "Field corrections. Allowed keys: work_type, venue.type, venue.short_name, "
                                "year, is_retracted, drop_author (value = exact author name to remove)."
                            ),
                            "additionalProperties": {"type": "string"},
                        },
                        "reasoning": {"type": "string"},
                    },
                    "required": [
                        "paper_index",
                        "verdict",
                        "confidence",
                        "is_by_tracked_researcher",
                        "reasoning",
                    ],
                },
            }
        },
        "required": ["verdicts"],
    },
}


# --------------------------------------------------------------------------------------
# Verifier
# --------------------------------------------------------------------------------------


class VerifierUnavailable(RuntimeError):
    """The model could not be reached or is not configured."""


#: Provider errors that mean "stop asking" rather than "this one answer was bad".
TRANSPORT_FAILURES = frozenset({"APIConnectionError", "AuthenticationError", "PermissionDeniedError"})


class Verifier:
    """Wraps the model call, the verdict cache, and the guards around both."""

    def __init__(self, settings: Settings, client: LLMClient | None = None) -> None:
        self.settings = settings
        self._client = client
        self._cache: dict[str, dict[str, Any]] | None = None

    # -- client -----------------------------------------------------------------

    def client(self) -> LLMClient:
        """The provider-neutral client. Which provider answers is `llm`'s business."""
        if self._client is not None:
            return self._client
        try:
            self._client = build_client(self.settings)
        except LLMUnavailable as exc:
            raise VerifierUnavailable(str(exc)) from exc
        return self._client

    # -- cache ------------------------------------------------------------------

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        if self._cache is None:
            self._cache = read_json(self.settings.verdict_cache_path, default={}) or {}
        return self._cache

    def _save_cache(self) -> None:
        if self._cache is not None:
            write_json(self.settings.verdict_cache_path, self._cache)

    @staticmethod
    def cache_key(paper: Paper) -> str:
        """Same paper, same content, same flags -> same verdict; do not pay twice."""
        content = json.dumps(
            paper.model_dump(mode="json", exclude={"first_seen", "last_updated", "verification", "sources"}),
            sort_keys=True,
        )
        flags = ",".join(sorted(f"{flag.code}:{flag.detail}" for flag in paper.flags))
        return stable_hash(paper.paper_id, content, flags)

    # -- entry point ------------------------------------------------------------

    def verify(
        self,
        papers: list[Paper],
        payload: PullPayload,
        ctx: RunContext,
        services: PullServices,
    ) -> None:
        cache = self._load_cache()
        pending: list[Paper] = []

        for paper in papers:
            cached = cache.get(self.cache_key(paper))
            if cached is not None:
                self._apply(paper, Verdict.model_validate(cached), ctx, services, payload)
                ctx.count("verify:cache_hit")
            else:
                pending.append(paper)

        if not pending:
            return

        batch_size = max(1, self.settings.verify_batch_size)
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            ctx.progress(start + len(batch), len(pending), f"batch of {len(batch)}")
            try:
                verdicts = self._verdicts_for(batch, payload, services)
            except VerifierUnavailable as exc:
                # No model, no shortcut: everything flagged stays out of the store.
                ctx.degrade(f"verification unavailable: {exc}")
                for paper in pending[start:]:
                    self._quarantine(paper, f"verification unavailable: {exc}", ctx)
                    ctx.count("verify:unavailable")
                return
            except Exception as exc:  # noqa: BLE001 - any model failure is a quarantine
                ctx.degrade(f"verification failed for a batch of {len(batch)}: {exc}")
                for paper in batch:
                    self._quarantine(paper, f"verification error: {exc}", ctx)
                    ctx.count("verify:error")
                continue

            answered: set[int] = set()
            for verdict in verdicts:
                if not 0 <= verdict.paper_index < len(batch):
                    ctx.degrade(f"model addressed paper_index {verdict.paper_index}, outside the batch")
                    continue
                if verdict.paper_index in answered:
                    ctx.degrade(f"model returned two verdicts for paper_index {verdict.paper_index}")
                    continue
                answered.add(verdict.paper_index)
                paper = batch[verdict.paper_index]
                self._apply(paper, verdict, ctx, services, payload)
                cache[self.cache_key(paper)] = verdict.model_dump(mode="json")

            for index, paper in enumerate(batch):
                if index not in answered:
                    self._quarantine(paper, "model returned no verdict for this paper", ctx)
                    ctx.count("verify:unanswered")

        self._save_cache()

    # -- model call -------------------------------------------------------------

    def _verdicts_for(self, batch: list[Paper], payload: PullPayload, services: PullServices) -> list[Verdict]:
        prompt = build_prompt(batch, payload, services)
        response = self._call(prompt)
        try:
            return self._parse(response)
        except (ValidationError, ValueError) as exc:
            # One retry, with the validation error handed back verbatim.
            retry = self._call(f"{prompt}\n\nYour previous response was rejected: {exc}\nReturn a valid tool call.")
            return self._parse(retry)

    def _call(self, prompt: str) -> Completion:
        client = self.client()
        try:
            return client.complete(
                system=SYSTEM_PROMPT,
                messages=[Message(role="user", text=prompt)],
                tools=[VERDICT_TOOL],
                force_tool=VERDICT_TOOL["name"],
                max_tokens=MAX_TOKENS,
            )
        except LLMUnavailable as exc:
            # A dead connection or a rejected key means the rest of the run is pointless;
            # a rate limit or a server hiccup is this batch's problem, not the run's.
            if exc.cause in TRANSPORT_FAILURES:
                raise VerifierUnavailable(str(exc)) from exc
            raise

    @staticmethod
    def _parse(completion: Completion) -> list[Verdict]:
        for call in completion.tool_calls:
            if call.name == VERDICT_TOOL["name"]:
                return VerdictBatch.model_validate(call.arguments).verdicts
        raise ValueError("response contained no report_verdicts tool call")

    # -- applying a verdict -----------------------------------------------------

    def _apply(
        self,
        paper: Paper,
        verdict: Verdict,
        ctx: RunContext,
        services: PullServices,
        payload: PullPayload,
    ) -> None:
        effective = verdict.verdict
        notes: list[str] = []

        if effective == "correct" and not verdict.corrections:
            effective = "uncertain"
            notes.append("model asked for a correction but supplied none")

        duplicate_of = verdict.duplicate_of
        if duplicate_of and duplicate_of not in services.papers and duplicate_of not in payload.working:
            notes.append(f"model named unknown duplicate target {duplicate_of!r}; ignored")
            duplicate_of = None

        applied: list[Correction] = []
        if effective == "correct":
            applied, refused, malformed = self._apply_corrections(paper, verdict.corrections)
            notes.extend(refused + malformed)
            if applied:
                pass
            elif malformed:
                # The model wanted a change we could not even parse — it may have been
                # reasoning about a different record. That is genuine doubt.
                effective = "uncertain"
            elif refused:
                # Every correction lost to a Crossref-authoritative field. That is policy
                # working as designed, not doubt about the paper: the model agreed the
                # work is the researcher's and only disputed a field we do not let it
                # touch. Keep the record (a source_conflict flag already marks the
                # dispute for a human) instead of quarantining a confirmed publication.
                effective = "accept"

        status = {
            "accept": VerificationStatus.LLM_OK,
            "correct": VerificationStatus.LLM_CORRECTED,
            "reject": VerificationStatus.QUARANTINED,
            "uncertain": VerificationStatus.QUARANTINED,
        }[effective]

        if status != VerificationStatus.QUARANTINED and verdict.confidence < self.settings.verify_confidence_floor:
            notes.append(f"confidence {verdict.confidence:.2f} below floor {self.settings.verify_confidence_floor:.2f}")
            status = VerificationStatus.QUARANTINED

        reasoning = verdict.reasoning
        if notes:
            reasoning = reasoning + " | " + " | ".join(notes)

        paper.verification = Verification(
            status=status,
            checked_by=self._checked_by(),
            confidence=verdict.confidence,
            reasoning=reasoning,
            corrections=applied,
            attribution_ok=verdict.is_by_tracked_researcher,
            duplicate_of=duplicate_of,
            checked_at=ctx.now,
            run_id=ctx.run.run_id,
        )
        ctx.count(f"verify:{status}")

    def _checked_by(self) -> str:
        """Which model signed this verdict. Also reached on the cache path, where no
        client has been built, so it must not require a key."""
        if self._client is not None:
            return f"{self._client.provider}/{self._client.model}"
        return describe(self.settings)

    @staticmethod
    def _quarantine(paper: Paper, reason: str, ctx: RunContext) -> None:
        paper.verification = Verification(
            status=VerificationStatus.QUARANTINED,
            checked_by="rules",
            reasoning=reason,
            checked_at=ctx.now,
            run_id=ctx.run.run_id,
        )

    def _apply_corrections(
        self, paper: Paper, corrections: dict[str, str]
    ) -> tuple[list[Correction], list[str], list[str]]:
        """Returns (applied, refused-by-policy, malformed). The two rejection kinds are
        kept apart because they mean opposite things about our confidence in the record:
        a refused correction means we trust Crossref over the model, a malformed one
        means we do not know what the model was looking at."""
        applied: list[Correction] = []
        refused: list[str] = []
        malformed: list[str] = []

        for field_name, new_value in corrections.items():
            locked = field_name in DOI_LOCKED_FIELDS and paper.field_provenance.get(_provenance_key(field_name)) == "crossref"
            if locked:
                refused.append(f"{field_name} is Crossref-authoritative for this DOI; correction refused")
                paper.flags.append(
                    Flag(
                        code=FlagCode.SOURCE_CONFLICT,
                        severity=FlagSeverity.WARN,
                        detail=f"model disputed Crossref value for {field_name}: {new_value!r}",
                    )
                )
                continue
            try:
                old = _set_field(paper, field_name, new_value)
            except (ValueError, KeyError) as exc:
                malformed.append(f"{field_name}: {exc}")
                continue
            applied.append(Correction(field=field_name, old=old, new=new_value))
        return applied, refused, malformed


def _provenance_key(field_name: str) -> str:
    return field_name.split(".", 1)[0]


def _set_field(paper: Paper, field_name: str, raw_value: str) -> str | None:
    """Apply one allowlisted correction; return the previous value for the audit trail."""
    match field_name:
        case "work_type":
            old = str(paper.work_type)
            paper.work_type = WorkType(raw_value)
            return old
        case "year":
            old = str(paper.year)
            year = int(raw_value)
            if not 1500 <= year <= datetime.now().year + 1:
                raise ValueError(f"year {year} is out of range")
            paper.year = year
            return old
        case "is_retracted":
            old = str(paper.is_retracted)
            paper.is_retracted = raw_value.strip().lower() in {"true", "yes", "1"}
            return old
        case "venue.type":
            if paper.venue is None:
                raise ValueError("record has no venue to correct")
            old = str(paper.venue.type)
            paper.venue = paper.venue.model_copy(update={"type": VenueType(raw_value)})
            return old
        case "venue.short_name":
            if paper.venue is None:
                raise ValueError("record has no venue to correct")
            old = paper.venue.short_name
            paper.venue = paper.venue.model_copy(update={"short_name": raw_value})
            return old
        case "drop_author":
            target = raw_value.strip().lower()
            remaining = [author for author in paper.authors if author.name.strip().lower() != target]
            if len(remaining) == len(paper.authors):
                raise ValueError(f"no author named {raw_value!r}")
            if not remaining:
                raise ValueError("refusing to remove the last author")
            paper.authors = [author.model_copy(update={"position": index}) for index, author in enumerate(remaining)]
            return raw_value
        case _:  # pragma: no cover - guarded by the Verdict validator
            raise KeyError(field_name)


# --------------------------------------------------------------------------------------
# Prompt construction
# --------------------------------------------------------------------------------------


def build_prompt(batch: list[Paper], payload: PullPayload, services: PullServices) -> str:
    sections: list[str] = []
    researcher_ids = sorted({rid for paper in batch for rid in paper.tracked_for})
    sections.append("## Tracked researchers\n" + json.dumps(_researcher_profiles(researcher_ids, services), indent=2))

    stored = _nearby_records(batch, services)
    if stored:
        sections.append("## Already stored (possible duplicate targets)\n" + json.dumps(stored, indent=2))

    papers_block = [_paper_block(index, paper, payload) for index, paper in enumerate(batch)]
    sections.append("## Papers to verify\n" + json.dumps(papers_block, indent=2, default=str))
    sections.append(f"Return exactly {len(batch)} verdicts, one per paper_index.")
    return "\n\n".join(sections)


def _researcher_profiles(researcher_ids: list[str], services: PullServices) -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    for researcher_id in researcher_ids:
        researcher = services.researcher(researcher_id)
        if researcher is None:
            continue
        corpus = services.papers.for_researcher(researcher_id)
        coauthors, _ = services.papers.corpus_signature(researcher_id)
        profiles.append(
            {
                "researcher_id": researcher_id,
                "display_name": researcher.display_name,
                "name_variants": researcher.name_variants,
                "affiliations": [a.name for a in researcher.affiliations],
                "fields": researcher.fields,
                "known_ids": researcher.ids.model_dump(exclude_none=True),
                "representative_titles": [paper.title for paper in corpus[:10]],
                "frequent_coauthor_surnames": sorted(coauthors)[:20],
            }
        )
    return profiles


def _nearby_records(batch: list[Paper], services: PullServices) -> list[dict[str, Any]]:
    """Stored records that a batch paper might be a duplicate of."""
    seen: dict[str, dict[str, Any]] = {}
    for paper in batch:
        for other in services.papers.by_title_norm(paper.title_norm):
            if other.paper_id != paper.paper_id:
                seen[other.paper_id] = {
                    "paper_id": other.paper_id,
                    "title": other.title,
                    "year": other.year,
                    "venue": other.venue.name if other.venue else None,
                    "doi": other.ids.doi,
                }
    return list(seen.values())[:20]


def _paper_block(index: int, paper: Paper, payload: PullPayload) -> dict[str, Any]:
    return {
        "paper_index": index,
        "paper_id": paper.paper_id,
        "tracked_for": paper.tracked_for,
        "flags": [{"code": str(flag.code), "severity": str(flag.severity), "detail": flag.detail} for flag in paper.flags],
        "record": {
            "title": paper.title,
            "year": paper.year,
            "publication_date": paper.publication_date,
            "work_type": str(paper.work_type),
            "venue": paper.venue.model_dump(mode="json") if paper.venue else None,
            "ids": paper.ids.model_dump(exclude_none=True),
            "authors": [
                {
                    "name": author.name,
                    "position": author.position,
                    "affiliations": author.raw_affiliations[:2],
                    "is_tracked": author.tracked_researcher_id,
                }
                for author in paper.authors[:30]
            ],
            "author_count": len(paper.authors),
            "abstract": (paper.abstract or "")[:600] or None,
            "topics": [topic.label for topic in paper.topics[:8]],
        },
        "source_variants": _variants(paper, payload),
        "field_provenance": paper.field_provenance,
    }


def _variants(paper: Paper, payload: PullPayload) -> list[dict[str, Any]]:
    """What each source said about this paper, before merging."""
    variants: list[dict[str, Any]] = []
    for candidate in payload.candidates:
        if candidate.paper_id != paper.paper_id or candidate.normalized is None:
            continue
        normalized = candidate.normalized
        variants.append(
            {
                "source": str(candidate.source),
                "source_id": candidate.source_id,
                "title": normalized.title,
                "year": normalized.year,
                "venue": normalized.venue.name if normalized.venue else None,
                "work_type": str(normalized.work_type),
                "authors": [author.name for author in normalized.authors[:15]],
                "attribution": str(candidate.attribution),
            }
        )
    return variants
