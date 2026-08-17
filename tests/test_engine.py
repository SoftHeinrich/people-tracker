"""Workflow engine: retries, degradation, failure, and exact resume."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from tracker.workflow.engine import RunContext, Stage, StageFailure, StoreMissingRun, TransientError, WorkflowEngine
from tracker.workflow.run_state import RunStore, StageStatus


class Payload(BaseModel):
    steps: list[str] = Field(default_factory=list)
    value: int = 0


def appending(name: str):
    def run(payload: Payload, ctx: RunContext) -> Payload:
        payload.steps.append(name)
        ctx.count("ran")
        return payload

    return run


def engine_for(settings, stages, sleep=lambda _: None) -> WorkflowEngine[Payload]:
    return WorkflowEngine(name="test", stages=stages, settings=settings, sleep=sleep)


class TestHappyPath:
    def test_stages_run_in_order_and_are_logged(self, settings):
        engine = engine_for(settings, [Stage(name="a", run=appending("a")), Stage(name="b", run=appending("b"))])
        run, payload = engine.start(Payload())

        assert payload.steps == ["a", "b"]
        assert [stage.status for stage in run.stages] == [StageStatus.OK, StageStatus.OK]
        assert run.finished_at is not None
        assert RunStore(settings.runs_dir).load_run(run.run_id).stages[0].counts == {"ran": 1}

    def test_a_stage_that_records_an_error_is_degraded_but_does_not_stop_the_run(self, settings):
        def flaky(payload: Payload, ctx: RunContext) -> Payload:
            ctx.degrade("one source was unreachable")
            return payload

        run, _ = engine_for(settings, [Stage(name="a", run=flaky), Stage(name="b", run=appending("b"))]).start(Payload())
        assert run.stage("a").status is StageStatus.DEGRADED
        assert run.stage("b").status is StageStatus.OK
        assert run.degraded and not run.failed

    def test_skip_if_marks_the_stage_skipped(self, settings):
        stages = [Stage(name="a", run=appending("a"), skip_if=lambda payload, ctx: True)]
        run, payload = engine_for(settings, stages).start(Payload())
        assert run.stage("a").status is StageStatus.SKIPPED
        assert payload.steps == []


class TestFailure:
    def test_transient_errors_are_retried_then_give_up(self, settings):
        attempts: list[int] = []

        def always_transient(payload: Payload, ctx: RunContext) -> Payload:
            attempts.append(1)
            raise TransientError("rate limited")

        with pytest.raises(StageFailure):
            engine_for(settings, [Stage(name="a", run=always_transient)]).start(Payload())
        assert len(attempts) == settings.stage_max_retries + 1

    def test_a_transient_error_that_clears_is_not_a_failure(self, settings):
        state = {"calls": 0}

        def flaky(payload: Payload, ctx: RunContext) -> Payload:
            state["calls"] += 1
            if state["calls"] == 1:
                raise TransientError("timeout")
            payload.value = 42
            return payload

        run, payload = engine_for(settings, [Stage(name="a", run=flaky)]).start(Payload())
        assert payload.value == 42
        assert run.stage("a").status is StageStatus.OK
        assert run.stage("a").attempts == 2

    def test_a_non_critical_stage_failing_does_not_stop_the_run(self, settings):
        def boom(payload: Payload, ctx: RunContext) -> Payload:
            raise RuntimeError("nope")

        stages = [Stage(name="a", run=boom, critical=False, retries=0), Stage(name="b", run=appending("b"))]
        run, payload = engine_for(settings, stages).start(Payload())
        assert payload.steps == ["b"]
        assert run.stage("a").status is StageStatus.DEGRADED

    def test_failure_carries_the_run_id_so_it_can_be_resumed(self, settings):
        def boom(payload: Payload, ctx: RunContext) -> Payload:
            raise RuntimeError("nope")

        with pytest.raises(StageFailure) as excinfo:
            engine_for(settings, [Stage(name="a", run=boom, retries=0)]).start(Payload())
        assert excinfo.value.run_id
        assert RunStore(settings.runs_dir).load_payload(excinfo.value.run_id, Payload) is not None


class TestResume:
    def test_resume_continues_from_the_failed_stage_and_matches_an_uninterrupted_run(self, settings):
        """The core guarantee: interrupt anywhere, resume, get the same result."""
        fail_at = {"stage": "c"}

        def maybe_boom(name: str):
            def run(payload: Payload, ctx: RunContext) -> Payload:
                if fail_at["stage"] == name:
                    raise RuntimeError(f"killed during {name}")
                payload.steps.append(name)
                return payload

            return run

        stages = [Stage(name=name, run=maybe_boom(name), retries=0) for name in ("a", "b", "c", "d")]
        engine = engine_for(settings, stages)

        with pytest.raises(StageFailure) as excinfo:
            engine.start(Payload())
        run_id = excinfo.value.run_id

        fail_at["stage"] = None  # the transient cause is gone
        run, payload = engine.resume(run_id, Payload)

        assert payload.steps == ["a", "b", "c", "d"]
        assert [stage.status for stage in run.stages] == [StageStatus.OK] * 4

    def test_completed_stages_are_not_run_twice(self, settings):
        calls: list[str] = []

        def counting(name: str):
            def run(payload: Payload, ctx: RunContext) -> Payload:
                calls.append(name)
                if name == "b" and calls.count("b") == 1:
                    raise RuntimeError("die once")
                payload.steps.append(name)
                return payload

            return run

        stages = [Stage(name=name, run=counting(name), retries=0) for name in ("a", "b")]
        engine = engine_for(settings, stages)
        with pytest.raises(StageFailure) as excinfo:
            engine.start(Payload())
        engine.resume(excinfo.value.run_id, Payload)

        assert calls == ["a", "b", "b"], "stage 'a' should not have run again"

    def test_resuming_an_unknown_run_is_an_error(self, settings):
        with pytest.raises(StoreMissingRun):
            engine_for(settings, []).resume("nope", Payload)
