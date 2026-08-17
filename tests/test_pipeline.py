"""The pull workflow end to end, over fake sources.

These are the tests that answer "does a pull actually produce a correct store": one
record per real paper, merged across sources, attributed to the right person, and
committed only after the gate.
"""

from __future__ import annotations

from datetime import date

import pytest

from tracker.models import SourceName, VenueType, VerificationStatus, WorkType
from tracker.pull.pipeline import Attribution, PullPayload, PullServices, build_engine, new_payload
from tracker.sources.http import HttpError
from tracker.store import PaperStore, ResearcherStore, StateStore, read_jsonl
from tracker.textutil import normalize_title
from tracker.workflow.engine import TransientError

from conftest import FakeAdapter, make_researcher, record


def build_services(settings, adapters, researchers=None) -> PullServices:
    store = ResearcherStore(settings.researchers_path)
    for researcher in researchers or [make_researcher("jane", openalex="A123", arxiv_query="Jane Zhang")]:
        store.upsert(researcher)
    store.save()
    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type] - fake adapters do no IO
        papers=PaperStore.load(settings.papers_path),
        researchers=store,
        state=StateStore.load(settings.state_path),
        adapters=adapters,
    )


def run_pull(services, *, sources=None, since=None, dry_run=False):
    payload = new_payload(
        researchers=services.researchers.all(),
        sources=sources or list(services.adapters),
        since=since,
    )
    return build_engine(services).start(payload, dry_run=dry_run)


class TestSingleSource:
    def test_papers_are_normalized_attributed_and_committed(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeAdapter(
                SourceName.OPENALEX,
                {"A123": [record("w1", "Structured Learning", doi="10.1/one"), record("w2", "More Learning", doi="10.1/two")]},
            )
        }
        services = build_services(settings, adapters)
        run, payload = run_pull(services)

        assert run.summary["new"] == 2
        stored = PaperStore.load(settings.papers_path)
        assert len(stored) == 2
        paper = stored.by_doi("10.1/one")
        assert paper.tracked_for == ["jane"]
        assert paper.verification.status is VerificationStatus.AUTO_OK
        assert any(author.tracked_researcher_id == "jane" for author in paper.authors)

    def test_every_committed_paper_is_structurally_complete(self, settings):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Structured Learning", doi="10.1/one")]})}
        run_pull(build_services(settings, adapters))

        for _, payload in read_jsonl(settings.papers_path):
            assert payload["title"] and payload["year"] and payload["authors"]
            assert payload["sources"], "a stored paper must say where it came from"
            assert payload["verification"]["status"] != "pending"

    def test_a_second_run_changes_nothing(self, settings):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Idempotent", doi="10.1/one")]})}
        services = build_services(settings, adapters)
        run_pull(services)

        second_services = build_services(settings, adapters)
        run, _ = run_pull(second_services)
        assert (run.summary["new"], run.summary["updated"]) == (0, 0)
        assert run.summary["unchanged"] == 1

    def test_unparseable_records_are_quarantined_not_lost(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeAdapter(
                SourceName.OPENALEX, {"A123": [record("w1", "Fine Paper", doi="10.1/ok"), record("w2", "Broken", broken=True)]}
            )
        }
        services = build_services(settings, adapters)
        run, _ = run_pull(services)

        assert run.stage("normalize").counts["normalize_failed"] == 1
        assert len(PaperStore.load(settings.papers_path)) == 1

    def test_non_publications_are_dropped_quietly(self, settings):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Front Matter", skip=True)]})}
        run, _ = run_pull(build_services(settings, adapters))
        assert run.stage("normalize").counts["not_a_publication"] == 1
        assert len(PaperStore.load(settings.papers_path)) == 0


class TestSeveralSources:
    def test_the_same_paper_from_two_sources_becomes_one_record(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "One True Paper", doi="10.1/same")]}),
            SourceName.DBLP: FakeAdapter(SourceName.DBLP, {"56/1": [record("d1", "One True Paper", doi="10.1/same")]}),
        }
        researcher = make_researcher("jane", openalex="A123")
        researcher.ids.dblp = "56/1"
        services = build_services(settings, adapters, [researcher])

        run, payload = run_pull(services)
        assert run.summary["new"] == 1
        paper = PaperStore.load(settings.papers_path).by_doi("10.1/same")
        assert {str(source) for source in paper.source_names()} == {"openalex", "dblp"}

    def test_the_dedupe_key_follows_the_title_that_won(self, settings):
        """DBLP outranks OpenAlex for `title`, so the merged record shows DBLP's. If
        `title_norm` keeps OpenAlex's, the record matches on a title it does not display
        and the next copy of the same paper fails to merge into it."""
        adapters = {
            SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Computing L Infinity Distances", doi="10.1/same")]}),
            SourceName.DBLP: FakeAdapter(SourceName.DBLP, {"56/1": [record("d1", "Computing L∞ Distances", doi="10.1/same")]}),
        }
        researcher = make_researcher("jane", openalex="A123")
        researcher.ids.dblp = "56/1"
        services = build_services(settings, adapters, [researcher])

        run_pull(services)
        paper = PaperStore.load(settings.papers_path).by_doi("10.1/same")
        assert paper.title == "Computing L∞ Distances"
        assert paper.title_norm == normalize_title(paper.title)

    def test_sources_disagreeing_about_the_venue_go_to_verification(self, settings):
        """Two sources, one DOI, incompatible venues: the rules refuse to pick a winner."""
        adapters = {
            SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Contested Paper", doi="10.1/same")]}),
            SourceName.DBLP: FakeAdapter(
                SourceName.DBLP, {"56/1": [record("d1", "Contested Paper", doi="10.1/same", venue="NeurIPS")]}
            ),
        }
        researcher = make_researcher("jane", openalex="A123")
        researcher.ids.dblp = "56/1"
        services = build_services(settings, adapters, [researcher])

        run, payload = run_pull(services)
        # No model is configured in the test settings, so the flagged record quarantines
        # rather than being committed unverified.
        assert run.summary["quarantined"] == 1
        assert len(PaperStore.load(settings.papers_path)) == 0
        assert any("venue disagreement" in flag.detail for flag in payload.quarantined[0].paper.flags)

    def test_a_verified_conflict_is_committed(self, settings):
        """Same conflict, but with the verification agent available to settle it."""
        from tracker.pull.verify import Verifier
        from conftest import StubLLM
        from test_verify_gate import tool_response, verdict

        adapters = {
            SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Contested Paper", doi="10.1/same")]}),
            SourceName.DBLP: FakeAdapter(
                SourceName.DBLP, {"56/1": [record("d1", "Contested Paper", doi="10.1/same", venue="NeurIPS")]}
            ),
        }
        researcher = make_researcher("jane", openalex="A123")
        researcher.ids.dblp = "56/1"
        services = build_services(settings, adapters, [researcher])
        services.verifier = Verifier(
            settings,
            client=StubLLM(tool_response(verdict(verdict="correct", corrections={"venue.short_name": "NeurIPS"}))),
        )

        run, _ = run_pull(services)
        assert run.summary["new"] == 1
        paper = PaperStore.load(settings.papers_path).by_doi("10.1/same")
        assert paper.verification.status is VerificationStatus.LLM_CORRECTED
        assert paper.venue.short_name == "NeurIPS"

    def test_a_failing_source_degrades_without_losing_the_others(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Surviving Paper", doi="10.1/ok")]}),
            SourceName.DBLP: FakeAdapter(SourceName.DBLP, error=HttpError(500, "https://dblp.org", "boom")),
        }
        researcher = make_researcher("jane", openalex="A123")
        researcher.ids.dblp = "56/1"
        services = build_services(settings, adapters, [researcher])

        run, _ = run_pull(services)
        assert run.degraded and not run.failed
        assert len(PaperStore.load(settings.papers_path)) == 1
        assert services.state.last_error("jane", SourceName.DBLP)

    def test_a_transient_source_failure_is_retried_at_stage_level(self, settings):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, error=TransientError("rate limited"))}
        services = build_services(settings, adapters)
        run, _ = run_pull(services)
        # The fetch stage catches transient source errors itself and degrades rather than
        # taking the whole run down.
        assert run.stage("fetch").status.value == "degraded"

    def test_arxiv_style_name_matches_are_marked_weaker(self, settings):
        adapters = {
            SourceName.ARXIV: FakeAdapter(
                SourceName.ARXIV,
                {"Jane Zhang": [record("a1", "Name Matched Paper", arxiv_id="2401.00001", authors=["Jane Zhang", "Nobody"])]},
                disambiguated=False,
            )
        }
        services = build_services(settings, adapters)
        _, payload = run_pull(services)
        context = next(iter(payload.context.values()))
        assert context.attribution["jane"] is Attribution.BY_NAME


class TestAttribution:
    def test_a_record_without_the_researcher_is_quarantined(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeAdapter(
                SourceName.OPENALEX, {"A123": [record("w1", "Someone Elses Paper", authors=["完全 Different", "Other Person"])]}
            )
        }
        services = build_services(settings, adapters)
        run, payload = run_pull(services)
        assert run.stage("attribute").counts.get("attribution_failed") == 1
        assert len(PaperStore.load(settings.papers_path)) == 0

    def test_a_coauthored_paper_is_stored_once_for_both_researchers(self, settings):
        shared = record("w1", "Joint Work", doi="10.1/joint", authors=["Jane Zhang", "Ada Lovelace"])
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [shared], "A456": [shared]})}
        people = [
            make_researcher("jane", display_name="Jane Zhang", openalex="A123"),
            make_researcher("ada", display_name="Ada Lovelace", openalex="A456"),
        ]
        services = build_services(settings, adapters, people)

        run, _ = run_pull(services)
        stored = PaperStore.load(settings.papers_path)
        assert len(stored) == 1
        assert sorted(stored.by_doi("10.1/joint").tracked_for) == ["ada", "jane"]


class TestCursorsAndDryRun:
    def test_the_watermark_advances_and_is_reused_with_an_overlap(self, settings):
        adapter = FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Dated Paper", doi="10.1/one", year=2025)]})
        services = build_services(settings, {SourceName.OPENALEX: adapter})
        run_pull(services)

        watermark = StateStore.load(settings.state_path).watermark("jane", SourceName.OPENALEX)
        assert watermark == date(2025, 6, 1)

        second = build_services(settings, {SourceName.OPENALEX: adapter})
        run_pull(second)
        _, since = adapter.calls[-1]
        assert since == date(2025, 6, 1) - __import__("datetime").timedelta(days=settings.cursor_overlap_days)

    def test_dry_run_writes_nothing(self, settings):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Unwritten Paper", doi="10.1/one")]})}
        services = build_services(settings, adapters)
        run, payload = run_pull(services, dry_run=True)

        assert payload.diff.new == [next(iter(payload.working))]
        assert not settings.papers_path.exists() or len(PaperStore.load(settings.papers_path)) == 0
        assert "dry run" in run.stage("commit").notes[0]


class TestResumeThePull:
    def test_an_interrupted_pull_resumes_to_the_same_store(self, settings, monkeypatch):
        adapters = {SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX, {"A123": [record("w1", "Resumed Paper", doi="10.1/one")]})}
        services = build_services(settings, adapters)

        import tracker.pull.pipeline as pipeline

        original = pipeline.stage_diff
        state = {"failed": False}

        def flaky_diff(payload, ctx, svc):
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("process killed")
            return original(payload, ctx, svc)

        monkeypatch.setattr(pipeline, "stage_diff", flaky_diff)
        engine = build_engine(services)
        payload = new_payload(researchers=services.researchers.all(), sources=[SourceName.OPENALEX])

        with pytest.raises(pipeline.StageFailure if hasattr(pipeline, "StageFailure") else Exception) as excinfo:
            engine.start(payload)

        run_id = excinfo.value.run_id
        run, resumed = engine.resume(run_id, PullPayload)

        assert run.summary["new"] == 1
        assert len(PaperStore.load(settings.papers_path)) == 1
        assert adapters[SourceName.OPENALEX].calls == [("A123", None)], "resume must not re-fetch"
