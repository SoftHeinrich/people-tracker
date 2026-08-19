"""The classification store: one `RankAssignment` per paper, in its own JSONL file.

Same shape as `store.PaperStore` — load into memory, mutate, rewrite atomically — and
for the same reason: the file is small, and a rewrite that either lands whole or not at
all is worth more than an in-place update.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from ..store import StoreError, atomic_write_text, dump_model, read_jsonl
from .models import RankAssignment
from .taxonomy import RANK_ORDER, CoreRank


class ClassificationStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._by_paper: dict[str, RankAssignment] = {}

    @classmethod
    def load(cls, path: Path) -> ClassificationStore:
        store = cls(path)
        for line_number, row in read_jsonl(path):
            try:
                assignment = RankAssignment.model_validate(row)
            except ValidationError as exc:
                raise StoreError(f"{path}:{line_number} is not a classification: {exc}") from exc
            store._by_paper[assignment.paper_id] = assignment
        return store

    def __len__(self) -> int:
        return len(self._by_paper)

    def __contains__(self, paper_id: str) -> bool:
        return paper_id in self._by_paper

    def get(self, paper_id: str) -> RankAssignment | None:
        return self._by_paper.get(paper_id)

    def all(self) -> list[RankAssignment]:
        return list(self._by_paper.values())

    def upsert(self, assignment: RankAssignment) -> None:
        self._by_paper[assignment.paper_id] = assignment

    def remove(self, paper_id: str) -> RankAssignment | None:
        return self._by_paper.pop(paper_id, None)

    def counts_by_rank(self) -> dict[CoreRank, int]:
        counts: dict[CoreRank, int] = {}
        for assignment in self._by_paper.values():
            counts[assignment.rank] = counts.get(assignment.rank, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: RANK_ORDER[item[0]]))

    def save(self) -> None:
        lines = [dump_model(assignment) for assignment in self._by_paper.values()]
        atomic_write_text(self.path, "\n".join(lines) + ("\n" if lines else ""))
