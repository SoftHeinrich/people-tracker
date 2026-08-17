"""The verification agent's guards, and the gate that nothing bypasses.

The model is stubbed everywhere here: these tests are about what the code does with an
answer, including a wrong, malicious or missing one.
"""

from __future__ import annotations

import pytest

from tracker.llm import Completion
from tracker.models import Flag, FlagCode, FlagSeverity, SourceName, Verification, VerificationStatus, WorkType
from tracker.pull.gate import apply_gate
from tracker.pull.pipeline import Attribution, PaperContext, PullPayload, PullServices
from tracker.pull.verify import Verifier, VerifierUnavailable
from tracker.store import PaperStore, ResearcherStore, StateStore
from tracker.workflow.engine import RunContext
from tracker.workflow.run_state import StageResult, WorkflowRun

from conftest import NOW, StubLLM, calls_tool, make_paper, make_researcher


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


def tool_response(*verdicts) -> Completion:
    """What the provider adapter hands back when the model reports its verdicts."""
    return calls_tool("report_verdicts", {"verdicts": list(verdicts)})


def verdict(index: int = 0, **overrides) -> dict:
    base = {
        "paper_index": index,
        "verdict": "accept",
        "confidence": 0.9,
        "is_by_tracked_researcher": True,
        "reasoning": "The affiliation and coauthors match the tracked researcher.",
    }
    return {**base, **overrides}


@pytest.fixture
def services(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    researchers.upsert(make_researcher("jane", display_name="Jane Zhang"))
    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type]
        papers=PaperStore(settings.papers_path),
        researchers=researchers,
        state=StateStore(settings.state_path),
        adapters={},
    )


@pytest.fixture
def ctx(settings) -> RunContext:
    run = WorkflowRun(run_id="test-run", workflow="pull", started_at=NOW)
    return RunContext(settings=settings, run=run, stage=StageResult(name="verify"), now=NOW)


def flagged(title: str = "A Questionable Paper", **kwargs):
    paper = make_paper(title, tracked_for=["jane"], **kwargs)
    paper.flags = [Flag(code=FlagCode.WEAK_ATTRIBUTION, severity=FlagSeverity.WARN, detail="name-only match")]
    return paper


def payload_with(*papers) -> PullPayload:
    payload = PullPayload(researcher_ids=["jane"], sources=[SourceName.OPENALEX])
    for paper in papers:
        payload.working[paper.paper_id] = paper
        payload.context[paper.paper_id] = PaperContext(
            paper_id=paper.paper_id, researcher_ids=["jane"], attribution={"jane": Attribution.BY_NAME}
        )
    return payload


# --------------------------------------------------------------------------------------
# Verifier
# --------------------------------------------------------------------------------------


class TestVerdictHandling:
    def test_accept_marks_the_paper_verified(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict()))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.LLM_OK
        assert paper.verification.checked_by == "stub/stub-model"

    def test_reject_quarantines(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(verdict="reject", is_by_tracked_researcher=False)))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED
        assert paper.verification.attribution_ok is False

    def test_low_confidence_quarantines_even_on_accept(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(confidence=0.3)))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED
        assert "below floor" in paper.verification.reasoning

    def test_allowed_correction_is_applied_and_recorded(self, settings, services, ctx):
        paper = flagged(work_type=WorkType.OTHER)
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={"work_type": "conference-paper"})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.work_type is WorkType.CONFERENCE_PAPER
        assert paper.verification.status is VerificationStatus.LLM_CORRECTED
        assert paper.verification.corrections[0].old == "other"

    def test_correct_without_corrections_becomes_uncertain(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED
        assert "supplied none" in paper.verification.reasoning

    def test_crossref_authoritative_fields_cannot_be_corrected(self, settings, services, ctx):
        paper = flagged()
        paper.field_provenance["venue"] = "crossref"
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={"venue.short_name": "NIPS"})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.venue.short_name is None
        assert "Crossref-authoritative" in paper.verification.reasoning

    def test_a_refused_correction_keeps_the_paper(self, settings, services, ctx):
        """The model lost an argument with Crossref about one field. That is the policy
        working, not doubt about the paper — quarantining here threw away confirmed
        publications (59 of them in the first real run)."""
        paper = flagged()
        paper.field_provenance["work_type"] = "crossref"
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={"work_type": "conference-paper"})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.LLM_OK
        assert paper.verification.attribution_ok is True
        assert any(flag.code is FlagCode.SOURCE_CONFLICT for flag in paper.flags)

    def test_a_malformed_correction_still_quarantines(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={"work_type": "pamphlet"})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED

    def test_dropping_an_author_renumbers_the_rest(self, settings, services, ctx):
        paper = flagged(authors=["Jane Zhang", "Spurious Person", "Ada Lovelace"])
        client = StubLLM(tool_response(verdict(verdict="correct", corrections={"drop_author": "Spurious Person"})))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert [author.name for author in paper.authors] == ["Jane Zhang", "Ada Lovelace"]
        assert [author.position for author in paper.authors] == [0, 1]


class TestGuards:
    def test_out_of_range_index_is_ignored_and_the_paper_quarantined(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(index=7)))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED
        assert "no verdict" in paper.verification.reasoning

    def test_unknown_duplicate_target_is_dropped(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict(duplicate_of="doi:10.9999/invented")))
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.duplicate_of is None
        assert "unknown duplicate target" in paper.verification.reasoning

    def test_forbidden_field_is_rejected_by_the_schema_then_retried(self, settings, services, ctx):
        paper = flagged()
        original_title = paper.title
        client = StubLLM(
            tool_response(verdict(verdict="correct", corrections={"title": "A Nicer Title"})),
            tool_response(verdict()),
        )
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.title == original_title
        assert len(client.calls) == 2, "the invalid response should have been retried once"
        assert paper.verification.status is VerificationStatus.LLM_OK

    def test_two_bad_responses_quarantine_the_batch(self, settings, services, ctx):
        paper = flagged()
        bad = tool_response({"paper_index": 0, "verdict": "definitely", "confidence": 5, "reasoning": ""})
        client = StubLLM(bad, bad)
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED
        assert ctx.stage.errors, "the stage should be marked degraded"

    def test_a_missing_tool_call_is_a_failure_not_an_acceptance(self, settings, services, ctx):
        empty = Completion(text="Looks fine to me!")
        client = StubLLM(empty, empty)
        paper = flagged()
        Verifier(settings, client=client).verify([paper], payload_with(paper), ctx, services)
        assert paper.verification.status is VerificationStatus.QUARANTINED

    def test_model_unavailable_quarantines_everything_flagged(self, settings, services, ctx):
        papers = [flagged("First Questionable Paper"), flagged("Second Questionable Paper")]
        verifier = Verifier(settings, client=None)  # no API key in the test settings
        verifier.verify(papers, payload_with(*papers), ctx, services)
        assert all(paper.verification.status is VerificationStatus.QUARANTINED for paper in papers)
        assert any("unavailable" in error for error in ctx.stage.errors)

    def test_verdicts_are_cached_so_a_rerun_costs_nothing(self, settings, services, ctx):
        paper = flagged()
        client = StubLLM(tool_response(verdict()))
        verifier = Verifier(settings, client=client)
        verifier.verify([paper], payload_with(paper), ctx, services)

        again = flagged()
        Verifier(settings, client=client).verify([again], payload_with(again), ctx, services)
        assert len(client.calls) == 1
        assert again.verification.status is VerificationStatus.LLM_OK


# --------------------------------------------------------------------------------------
# Gate
# --------------------------------------------------------------------------------------


class TestGate:
    def test_only_verified_statuses_survive(self, services, ctx):
        accepted = []
        for status in VerificationStatus:
            paper = make_paper(f"Paper in state {status}", tracked_for=["jane"])
            paper.verification = Verification(status=status, checked_by="rules")
            payload = payload_with(paper)
            apply_gate(payload, ctx, services)
            if paper.paper_id in payload.working:
                accepted.append(status)
        assert set(accepted) == {
            VerificationStatus.AUTO_OK,
            VerificationStatus.LLM_OK,
            VerificationStatus.LLM_CORRECTED,
            VerificationStatus.HUMAN_OK,
        }

    def test_an_unverified_record_never_reaches_the_store(self, services, ctx):
        paper = make_paper("Never Verified", tracked_for=["jane"])  # status defaults to pending
        payload = payload_with(paper)
        apply_gate(payload, ctx, services)
        assert payload.working == {}
        assert payload.quarantined[0].reason.startswith("not verified")

    def test_withdrawn_attribution_quarantines_a_singly_tracked_paper(self, services, ctx):
        paper = make_paper("Namesake", tracked_for=["jane"])
        paper.authors[0].tracked_researcher_id = "jane"
        paper.verification = Verification(status=VerificationStatus.LLM_OK, attribution_ok=False, confidence=0.9)
        payload = payload_with(paper)
        apply_gate(payload, ctx, services)
        assert payload.working == {}
        assert paper.tracked_for == []
        assert paper.authors[0].tracked_researcher_id is None

    def test_ambiguous_withdrawal_with_several_researchers_is_quarantined_not_guessed(self, services, ctx):
        paper = make_paper("Shared", tracked_for=["jane", "ada"])
        paper.verification = Verification(status=VerificationStatus.LLM_OK, attribution_ok=False, confidence=0.9)
        payload = payload_with(paper)
        apply_gate(payload, ctx, services)
        assert payload.working == {}
        assert paper.tracked_for == ["jane", "ada"], "no attribution should be guessed away"

    def test_confirmed_duplicate_folds_into_its_target(self, services, ctx):
        target = make_paper("The Original", doi="10.1/original", tracked_for=["jane"])
        target.verification = Verification(status=VerificationStatus.AUTO_OK)
        duplicate = make_paper("The Original, Reprinted", tracked_for=["jane"], source=SourceName.DBLP)
        duplicate.verification = Verification(
            status=VerificationStatus.LLM_OK, confidence=0.95, duplicate_of=target.paper_id
        )

        payload = payload_with(target, duplicate)
        apply_gate(payload, ctx, services)

        assert duplicate.paper_id not in payload.working
        assert target.paper_id in payload.working
        assert payload.diff.dropped == [duplicate.paper_id]
        assert SourceName.DBLP in payload.working[target.paper_id].source_names()
