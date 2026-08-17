"""Stage runner.

A workflow is an ordered list of `Stage`s over one serializable payload. After every
stage the engine writes the run log and a payload snapshot, so an interrupted run can
be resumed with `--resume <run_id>` and continue from the first stage that did not
complete. Stages must therefore be deterministic functions of (payload, context):
given the same payload they produce the same output, which is what makes a resumed run
equivalent to an uninterrupted one.

Failure model:

* `TransientError` — retried with exponential backoff up to the stage's retry budget.
* Any other exception — the stage is marked FAILED. If the stage is `critical`
  (the default) the run stops there; the payload snapshot survives for a resume.
* A stage that finishes but records errors of its own is marked DEGRADED. The run
  continues, and the degradation shows up in the run log and in the exit code.
"""

from __future__ import annotations

import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Generic, TypeVar

from pydantic import BaseModel

from ..config import Settings
from .run_state import RunStore, StageResult, StageStatus, WorkflowRun, new_run_id

P = TypeVar("P", bound=BaseModel)


class TransientError(RuntimeError):
    """Retryable failure — a timeout, a 5xx, a rate limit that outlived its backoff."""


class StageFailure(RuntimeError):
    """Raised by the engine when a critical stage fails."""

    def __init__(self, stage_name: str, cause: BaseException, run_id: str | None = None) -> None:
        super().__init__(f"stage {stage_name!r} failed: {cause}")
        self.stage_name = stage_name
        self.cause = cause
        self.run_id = run_id


@dataclass(slots=True)
class RunContext:
    """Handed to every stage: settings, the run log, and the current stage's result."""

    settings: Settings
    run: WorkflowRun
    stage: StageResult
    dry_run: bool = False
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    #: Called as work inside a stage completes. A pull spends minutes in two stages and
    #: hours in none of the others, and a run that prints nothing for twenty minutes is
    #: indistinguishable from a run that has hung — which is how people lose trust in it.
    on_progress: Callable[[str, int, int, str], None] | None = None

    def progress(self, done: int, total: int, detail: str = "") -> None:
        if self.on_progress is not None:
            self.on_progress(self.stage.name, done, total, detail)

    def count(self, key: str, amount: int = 1) -> None:
        self.stage.count(key, amount)

    def note(self, message: str) -> None:
        self.stage.note(message)

    def degrade(self, message: str) -> None:
        """Record a non-fatal problem: the run continues but is reported as degraded."""
        self.stage.error(message)


@dataclass(slots=True)
class Stage(Generic[P]):
    name: str
    run: Callable[[P, RunContext], P]
    retries: int | None = None  # None -> settings.stage_max_retries
    critical: bool = True
    skip_if: Callable[[P, RunContext], bool] | None = None


class WorkflowEngine(Generic[P]):
    def __init__(
        self,
        *,
        name: str,
        stages: list[Stage[P]],
        settings: Settings,
        run_store: RunStore | None = None,
        sleep: Callable[[float], None] = time.sleep,
        on_progress: Callable[[str, int, int, str], None] | None = None,
    ) -> None:
        self.name = name
        self.stages = stages
        self.settings = settings
        self.run_store = run_store or RunStore(settings.runs_dir)
        self._sleep = sleep
        self._on_progress = on_progress

    # -- entry points -----------------------------------------------------------

    def start(
        self,
        payload: P,
        *,
        dry_run: bool = False,
        params: dict[str, object] | None = None,
        run_id: str | None = None,
    ) -> tuple[WorkflowRun, P]:
        now = datetime.now(timezone.utc)
        run = WorkflowRun(
            run_id=run_id or new_run_id(now),
            workflow=self.name,
            started_at=now,
            dry_run=dry_run,
            params=dict(params or {}),
            stages=[StageResult(name=stage.name) for stage in self.stages],
        )
        return self._execute(run, payload)

    def resume(self, run_id: str, payload_model: type[P]) -> tuple[WorkflowRun, P]:
        run = self.run_store.load_run(run_id)
        if run is None:
            raise StoreMissingRun(run_id)
        payload = self.run_store.load_payload(run_id, payload_model)
        if payload is None:
            raise StoreMissingRun(run_id)
        # A stage that was mid-flight when the process died is retried from the top:
        # stages are deterministic, so redoing one is safe.
        for stage in run.stages:
            if stage.status in (StageStatus.RUNNING, StageStatus.FAILED):
                stage.status = StageStatus.PENDING
                stage.started_at = None
                stage.finished_at = None
                # Keep the earlier failure visible in the log, but do not let it mark the
                # fresh attempt degraded — that would make every resumed run look broken.
                for error in stage.errors:
                    stage.note(f"previous attempt: {error}")
                stage.errors.clear()
        return self._execute(run, payload)  # type: ignore[arg-type]

    # -- core loop --------------------------------------------------------------

    def _execute(self, run: WorkflowRun, payload: P) -> tuple[WorkflowRun, P]:
        self.settings.ensure_dirs()
        completed = run.completed_stages()

        for stage in self.stages:
            result = run.stage(stage.name)
            if result is None:  # stage added since the run started
                result = StageResult(name=stage.name)
                run.stages.append(result)
            if stage.name in completed:
                continue

            context = RunContext(
                settings=self.settings,
                run=run,
                stage=result,
                dry_run=run.dry_run,
                on_progress=self._on_progress,
            )

            if stage.skip_if is not None and stage.skip_if(payload, context):
                result.status = StageStatus.SKIPPED
                result.finished_at = datetime.now(timezone.utc)
                self._checkpoint(run, payload)
                continue

            try:
                payload = self._run_stage(stage, payload, context, run)
            except StageFailure as failure:
                failure.run_id = run.run_id
                run.finished_at = datetime.now(timezone.utc)
                self._checkpoint(run, payload)
                raise

            self._checkpoint(run, payload)

        run.finished_at = datetime.now(timezone.utc)
        self._checkpoint(run, payload)
        return run, payload

    def _run_stage(self, stage: Stage[P], payload: P, context: RunContext, run: WorkflowRun) -> P:
        result = context.stage
        budget = stage.retries if stage.retries is not None else self.settings.stage_max_retries
        result.status = StageStatus.RUNNING
        result.started_at = datetime.now(timezone.utc)

        attempt = 0
        while True:
            attempt += 1
            result.attempts = attempt
            try:
                output = stage.run(payload, context)
            except TransientError as exc:
                if attempt > budget:
                    result.error(f"transient failure after {attempt} attempts: {exc}")
                    return self._fail(stage, result, exc, payload)
                delay = min(2.0 ** (attempt - 1), 30.0)
                result.note(f"attempt {attempt} failed ({exc}); retrying in {delay:.0f}s")
                self._checkpoint(run, payload)
                self._sleep(delay)
                continue
            except Exception as exc:  # noqa: BLE001 - recorded, then re-raised as StageFailure
                result.error(f"{type(exc).__name__}: {exc}")
                result.note(traceback.format_exc(limit=3))
                return self._fail(stage, result, exc, payload)

            result.finished_at = datetime.now(timezone.utc)
            result.status = StageStatus.DEGRADED if result.errors else StageStatus.OK
            return output

    def _fail(self, stage: Stage[P], result: StageResult, exc: BaseException, payload: P) -> P:
        result.finished_at = datetime.now(timezone.utc)
        result.status = StageStatus.FAILED
        if stage.critical:
            raise StageFailure(stage.name, exc)
        result.status = StageStatus.DEGRADED
        return payload

    def _checkpoint(self, run: WorkflowRun, payload: P) -> None:
        self.run_store.save_run(run)
        self.run_store.save_payload(run.run_id, payload)


class StoreMissingRun(RuntimeError):
    def __init__(self, run_id: str) -> None:
        super().__init__(f"no resumable run {run_id!r}: log or payload snapshot is missing")
        self.run_id = run_id
