"""Run log: what each stage did, persisted after every stage so a run can be resumed.

Two files per run live under `data/runs/`:

* `<run_id>.json`      — the human-readable log (`tracker audit --run`).
* `<run_id>.payload.json` — the batch snapshot the engine resumes from.

The payload snapshot is what makes resume exact rather than approximate: the resumed
run picks up the same records the interrupted one was carrying, instead of re-fetching
and possibly seeing a different upstream state.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..store import atomic_write_text, read_json


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    OK = "ok"
    DEGRADED = "degraded"  # completed, but something was skipped or fell back
    FAILED = "failed"
    SKIPPED = "skipped"


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: StageStatus = StageStatus.PENDING
    attempts: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)

    def count(self, key: str, amount: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + amount

    def note(self, message: str) -> None:
        self.notes.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)


class WorkflowRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    workflow: str
    started_at: datetime
    finished_at: datetime | None = None
    dry_run: bool = False
    params: dict[str, Any] = Field(default_factory=dict)
    stages: list[StageResult] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)

    def stage(self, name: str) -> StageResult | None:
        return next((stage for stage in self.stages if stage.name == name), None)

    def completed_stages(self) -> set[str]:
        return {s.name for s in self.stages if s.status in (StageStatus.OK, StageStatus.DEGRADED, StageStatus.SKIPPED)}

    @property
    def failed(self) -> bool:
        return any(stage.status == StageStatus.FAILED for stage in self.stages)

    @property
    def degraded(self) -> bool:
        return any(stage.status == StageStatus.DEGRADED for stage in self.stages)


def new_run_id(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(2)}"


class RunStore:
    """Reads and writes run logs and payload snapshots."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir

    def log_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{run_id}.json"

    def payload_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{run_id}.payload.json"

    def save_run(self, run: WorkflowRun) -> None:
        atomic_write_text(self.log_path(run.run_id), run.model_dump_json(indent=2) + "\n")

    def load_run(self, run_id: str) -> WorkflowRun | None:
        payload = read_json(self.log_path(run_id))
        return WorkflowRun.model_validate(payload) if payload is not None else None

    def save_payload(self, run_id: str, payload: BaseModel) -> None:
        atomic_write_text(self.payload_path(run_id), payload.model_dump_json() + "\n")

    def load_payload(self, run_id: str, model: type[BaseModel]) -> BaseModel | None:
        payload = read_json(self.payload_path(run_id))
        return model.model_validate(payload) if payload is not None else None

    def list_runs(self, limit: int = 20) -> list[WorkflowRun]:
        if not self.runs_dir.exists():
            return []
        paths = sorted(
            (p for p in self.runs_dir.glob("*.json") if not p.name.endswith(".payload.json")),
            reverse=True,
        )
        runs: list[WorkflowRun] = []
        for path in paths[:limit]:
            payload = read_json(path)
            if payload is not None:
                runs.append(WorkflowRun.model_validate(payload))
        return runs
