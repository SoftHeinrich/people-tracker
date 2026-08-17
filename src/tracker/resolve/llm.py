"""Ranking candidate people with the model.

The model's job here is narrow: given clusters that were built from hard evidence, say
which one the user most likely means, why, and what to ask if it cannot tell. It cannot
introduce a person, an id, or a paper — the returned `cluster_index` is checked against
the input set, and everything downstream reads from the cluster, never from the model's
prose.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import Settings
from ..llm import Completion, LLMClient, LLMUnavailable, Message, build_client
from ..sources.base import Hints
from .candidates import Cluster

MAX_TOKENS = 2048

SYSTEM_PROMPT = """You help disambiguate researchers for a publication tracker.

You are given a searched name, any hints the user supplied, and a list of candidate \
people. Each candidate was assembled from one or more bibliographic sources and shows \
affiliations, recent paper titles and frequent coauthors.

Rank the candidates by how likely each is the person the user means. Judge on the \
evidence shown — affiliation match, field match, coauthors, activity. If two candidates \
are plausible and the evidence cannot separate them, say so with a low confidence and \
supply a short disambiguating question the user can answer in one line.

Never invent a candidate: only rank the ones given, by index."""


class RankedCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster_index: int
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class Ranking(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ranked: list[RankedCandidate]
    disambiguating_question: str | None = None


RANK_TOOL: dict[str, Any] = {
    "name": "rank_candidates",
    "description": "Rank the candidate people, most likely first.",
    "input_schema": {
        "type": "object",
        "properties": {
            "ranked": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "cluster_index": {"type": "integer"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "reasoning": {"type": "string"},
                    },
                    "required": ["cluster_index", "confidence", "reasoning"],
                },
            },
            "disambiguating_question": {
                "type": ["string", "null"],
                "description": "A single question for the user when the evidence cannot separate the top candidates.",
            },
        },
        "required": ["ranked"],
    },
}


class RankingUnavailable(RuntimeError):
    """No model configured or reachable; the caller falls back to plain evidence."""


def rank_clusters(
    clusters: list[Cluster],
    name: str,
    hints: Hints,
    settings: Settings,
    *,
    client: LLMClient | None = None,
) -> Ranking:
    """Ask the model to rank clusters. Raises `RankingUnavailable` if it cannot."""
    if not clusters:
        return Ranking(ranked=[])
    try:
        model_client = client or build_client(settings)
    except LLMUnavailable as exc:
        raise RankingUnavailable(str(exc)) from exc

    prompt = json.dumps(
        {
            "searched_name": name,
            "hints": {"affiliation": hints.affiliation, "fields": hints.fields, "orcid": hints.orcid},
            "candidates": [{"cluster_index": index, **cluster.as_dict()} for index, cluster in enumerate(clusters)],
        },
        indent=2,
        default=str,
    )

    try:
        completion = model_client.complete(
            system=SYSTEM_PROMPT,
            messages=[Message(role="user", text=prompt)],
            tools=[RANK_TOOL],
            force_tool=RANK_TOOL["name"],
            max_tokens=MAX_TOKENS,
        )
    except LLMUnavailable as exc:  # any transport failure is "no ranking"
        raise RankingUnavailable(str(exc)) from exc

    ranking = _parse(completion)
    # Guard: the model may only point at candidates it was given.
    valid = [entry for entry in ranking.ranked if 0 <= entry.cluster_index < len(clusters)]
    seen: set[int] = set()
    deduped: list[RankedCandidate] = []
    for entry in valid:
        if entry.cluster_index not in seen:
            seen.add(entry.cluster_index)
            deduped.append(entry)
    return Ranking(ranked=deduped, disambiguating_question=ranking.disambiguating_question)


def _parse(completion: Completion) -> Ranking:
    for call in completion.tool_calls:
        if call.name == RANK_TOOL["name"]:
            try:
                return Ranking.model_validate(call.arguments)
            except ValidationError as exc:
                raise RankingUnavailable(f"malformed ranking: {exc}") from exc
    raise RankingUnavailable("response contained no rank_candidates tool call")
