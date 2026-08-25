"""What a classification is, once it has been made.

A `RankAssignment` is deliberately more than a rank. It names the table entry the rank
was read off, the string that matched it, the method that did the matching and the
version and digest of the table in force at the time — everything needed to re-derive
the same answer later, or to see that the table has moved underneath it.

Assignments live in their own file (`data/classifications.jsonl`), not on the `Paper`.
`pull/gate.py` is the only writer of `papers.jsonl` and that stays true: classifying a
paper never rewrites the bibliographic record it classifies.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from ..models import Strict
from .taxonomy import CoreRank


class ClassificationMethod(StrEnum):
    """How the venue was placed in the taxonomy."""

    EXACT_ACRONYM = "exact_acronym"
    EXACT_TITLE = "exact_title"
    ALIAS = "alias"
    DBLP_KEY = "dblp_key"  # the venue named by the record's own DBLP key
    TITLE_SUBSTRING = "title_substring"  # the table's title, quoted inside the venue string
    LLM_MATCHED = "llm_matched"  # the model chose among candidates the table produced
    NOT_APPLICABLE = "not_applicable"  # not the kind of work CORE ranks
    NO_MATCH = "no_match"  # a conference paper the table does not list
    HUMAN = "human"


class ClassificationStatus(StrEnum):
    """The gate's vocabulary. `classify.gate.COMMITTABLE` names the ones it trusts."""

    PENDING = "pending"
    RULE_OK = "rule_ok"
    LLM_OK = "llm_ok"
    NOT_APPLICABLE = "not_applicable"
    UNMATCHED = "unmatched"
    QUARANTINED = "quarantined"
    HUMAN_OK = "human_ok"


class RankAssignment(Strict):
    paper_id: str
    rank: CoreRank
    status: ClassificationStatus
    method: ClassificationMethod
    #: The table entry this rank was read off. None for not-applicable and unmatched,
    #: which are statements about the lookup rather than about a venue.
    entry_key: str | None = None
    entry_acronym: str | None = None
    entry_title: str | None = None
    edition: str | None = None
    #: The exact venue string that matched, so a wrong assignment can be traced to it.
    matched_on: str | None = None
    venue_name: str | None = None
    confidence: float = 1.0
    checked_by: str = "rules"  # "rules", a model id, or "human"
    reasoning: str | None = None
    taxonomy_version: str
    taxonomy_digest: str
    run_id: str | None = None
    classified_at: datetime


class ClassificationRefusal(Strict):
    """A classification the gate refused, kept in full so a human can adjudicate it."""

    paper_id: str
    title: str
    venue: str | None = None
    reason: str
    attempted: RankAssignment | None = None
    run_id: str | None = None
    refused_at: datetime
