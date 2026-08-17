"""Reading and adjudicating the quarantine file.

The gate writes here; a human (or a chat session acting for one) decides what happens
next. Shared by the CLI and the chat tools so that "accept" means the same thing in both:
the record enters the store marked `human_ok`, with the audit trail of why it was held.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .models import QuarantineRecord, VerificationStatus
from .store import PaperStore, append_jsonl, read_jsonl
from .config import Settings


@dataclass(slots=True)
class Resolution:
    paper_id: str
    action: str  # accepted | discarded | not_found
    title: str = ""


def load(settings: Settings) -> list[QuarantineRecord]:
    return [QuarantineRecord.model_validate(payload) for _, payload in read_jsonl(settings.quarantine_path)]


def rewrite(settings: Settings, records: list[QuarantineRecord]) -> None:
    settings.quarantine_path.unlink(missing_ok=True)
    if records:
        append_jsonl(settings.quarantine_path, records)


def resolve(
    settings: Settings,
    papers: PaperStore,
    paper_id: str,
    action: str,
    *,
    now: datetime | None = None,
) -> Resolution:
    """Accept a held record into the store, or discard it.

    Accepting is a human decision and is recorded as one — `checked_by="human"` — so a
    later audit can tell it apart from a record the model cleared.
    """
    if action not in ("accept", "discard"):
        raise ValueError(f"action must be 'accept' or 'discard', not {action!r}")

    records = load(settings)
    remaining = [record for record in records if record.paper.paper_id != paper_id]
    if len(remaining) == len(records):
        return Resolution(paper_id=paper_id, action="not_found")

    record = next(record for record in records if record.paper.paper_id == paper_id)
    if action == "accept":
        paper = record.paper
        paper.verification = paper.verification.model_copy(
            update={
                "status": VerificationStatus.HUMAN_OK,
                "checked_by": "human",
                "checked_at": now or datetime.now(timezone.utc),
            }
        )
        papers.upsert(paper)
        papers.save()

    rewrite(settings, remaining)
    return Resolution(paper_id=paper_id, action="accepted" if action == "accept" else "discarded", title=record.paper.title)
