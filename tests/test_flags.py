"""One test per flag code, plus the negative case that keeps the cheap path cheap."""

from __future__ import annotations

from datetime import date

import pytest

from tracker.models import FlagCode, FlagSeverity, VenueType, WorkType
from tracker.pull.flags import evaluate_flags
from tracker.pull.pipeline import Attribution, PaperContext, PullServices
from tracker.sources.http import HttpClient
from tracker.store import PaperStore, ResearcherStore, StateStore

from conftest import make_paper, make_researcher


@pytest.fixture
def services(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    researchers.upsert(make_researcher("jane", display_name="Jane Zhang"))
    researchers.upsert(make_researcher("ada", display_name="Ada Lovelace"))
    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type] - no network in these tests
        papers=PaperStore(settings.papers_path),
        researchers=researchers,
        state=StateStore(settings.state_path),
        adapters={},
    )


def context(**kwargs) -> PaperContext:
    base = {"paper_id": "p1", "researcher_ids": ["jane"], "attribution": {"jane": Attribution.BY_ID}}
    return PaperContext(**{**base, **kwargs})


def codes(flags) -> set[FlagCode]:
    return {flag.code for flag in flags}


class TestNoFlags:
    def test_a_clean_record_costs_nothing(self, services):
        paper = make_paper("A Perfectly Ordinary Paper", tracked_for=["jane"])
        assert evaluate_flags(paper, context(), services, {}) == []

    def test_several_clean_records_stay_clean(self, services):
        """Guards the fast path: if this starts flagging, every pull starts paying the LLM."""
        papers = [
            make_paper("Structured Prediction at Scale", tracked_for=["jane"]),
            make_paper("Conference Work", work_type=WorkType.CONFERENCE_PAPER, venue="NeurIPS", venue_type=VenueType.CONFERENCE),
            make_paper("A Preprint", work_type=WorkType.PREPRINT, venue="arXiv", venue_type=VenueType.PREPRINT_SERVER),
        ]
        assert all(evaluate_flags(paper, context(), services, {}) == [] for paper in papers)


class TestRules:
    def test_weak_attribution_when_nothing_corroborates_a_name_match(self, services):
        paper = make_paper("Namesake Paper", authors=["Jane Zhang", "Nobody Known"], tracked_for=["jane"])
        flags = evaluate_flags(paper, context(attribution={"jane": Attribution.BY_NAME}), services, {})
        assert FlagCode.WEAK_ATTRIBUTION in codes(flags)

    def test_name_match_backed_by_two_known_coauthors_is_accepted(self, services):
        paper = make_paper("Corroborated", authors=["Jane Zhang", "Ada Lovelace", "Alan Turing"], tracked_for=["jane"])
        corpus = {"jane": ({"lovelace", "turing"}, set())}
        flags = evaluate_flags(paper, context(attribution={"jane": Attribution.BY_NAME}), services, corpus)
        assert FlagCode.WEAK_ATTRIBUTION not in codes(flags)

    def test_name_match_backed_by_affiliation_is_accepted(self, services):
        paper = make_paper("Corroborated", authors=["Jane Zhang", "Nobody Known"], tracked_for=["jane"])
        paper.authors[0].tracked_researcher_id = "jane"
        paper.authors[0].raw_affiliations = ["Karlsruhe Institute of Technology, Germany"]
        corpus = {"jane": (set(), {"karlsruhe institute of technology"})}
        flags = evaluate_flags(paper, context(attribution={"jane": Attribution.BY_NAME}), services, corpus)
        assert FlagCode.WEAK_ATTRIBUTION not in codes(flags)

    def test_homonym_risk_for_a_high_collision_surname(self, services):
        paper = make_paper("Something", authors=["Jane Zhang", "Unknown Person"], tracked_for=["jane"])
        flags = evaluate_flags(paper, context(attribution={"jane": Attribution.BY_NAME}), services, {})
        assert FlagCode.HOMONYM_RISK in codes(flags)

    def test_no_homonym_risk_when_the_id_matched(self, services):
        paper = make_paper("Something", authors=["Jane Zhang"], tracked_for=["jane"])
        flags = evaluate_flags(paper, context(attribution={"jane": Attribution.BY_ID}), services, {})
        assert FlagCode.HOMONYM_RISK not in codes(flags)

    def test_fuzzy_duplicate(self, services):
        flags = evaluate_flags(make_paper(), context(match_ambiguous=True, match_detail="0.96 against x"), services, {})
        assert FlagCode.FUZZY_DUPLICATE in codes(flags)

    def test_source_conflict_passes_the_conflict_text_through(self, services):
        flags = evaluate_flags(make_paper(), context(conflicts=["year disagreement: 2020 vs 2024"]), services, {})
        conflict = next(flag for flag in flags if flag.code is FlagCode.SOURCE_CONFLICT)
        assert "2020 vs 2024" in conflict.detail

    def test_missing_authors_blocks(self, services):
        paper = make_paper("A Paper With No Authors", authors=[])
        flags = evaluate_flags(paper, context(), services, {})
        missing = next(flag for flag in flags if flag.code is FlagCode.MISSING_CORE)
        assert missing.severity is FlagSeverity.BLOCK

    def test_missing_venue_only_warns(self, services):
        paper = make_paper("A Paper Without A Venue", venue=None)
        missing = next(flag for flag in evaluate_flags(paper, context(), services, {}) if flag.code is FlagCode.MISSING_CORE)
        assert missing.severity is FlagSeverity.WARN

    def test_type_ambiguous_for_an_unstated_type(self, services):
        paper = make_paper("Untyped Work", work_type=WorkType.OTHER)
        assert FlagCode.TYPE_AMBIGUOUS in codes(evaluate_flags(paper, context(), services, {}))

    def test_type_ambiguous_for_a_preprint_at_a_journal(self, services):
        paper = make_paper("Published Preprint", work_type=WorkType.PREPRINT, venue="Nature", venue_type=VenueType.JOURNAL)
        assert FlagCode.TYPE_AMBIGUOUS in codes(evaluate_flags(paper, context(), services, {}))

    def test_implausible_future_year_blocks(self, services):
        paper = make_paper("From The Future", year=date.today().year + 5)
        flag = next(f for f in evaluate_flags(paper, context(), services, {}) if f.code is FlagCode.IMPLAUSIBLE)
        assert flag.severity is FlagSeverity.BLOCK

    def test_implausible_author_count_without_a_consortium(self, services):
        paper = make_paper("Big Collaboration", authors=[f"Author {i}" for i in range(250)])
        assert FlagCode.IMPLAUSIBLE in codes(evaluate_flags(paper, context(), services, {}))

    def test_a_named_consortium_excuses_the_author_count(self, services):
        authors = [f"Author {i}" for i in range(250)] + ["The ATLAS Collaboration"]
        paper = make_paper("Big Collaboration", authors=authors)
        assert FlagCode.IMPLAUSIBLE not in codes(evaluate_flags(paper, context(), services, {}))

    def test_front_matter_titles_are_flagged(self, services):
        paper = make_paper("Erratum: Something Went Wrong Earlier")
        assert FlagCode.IMPLAUSIBLE in codes(evaluate_flags(paper, context(), services, {}))

    def test_retraction_signal_from_the_source(self, services):
        paper = make_paper("A Withdrawn Result")
        paper.is_retracted = True
        assert FlagCode.RETRACTION_SIGNAL in codes(evaluate_flags(paper, context(), services, {}))

    def test_flags_are_ordered_most_severe_first(self, services):
        paper = make_paper("Untyped Work With No Authors", authors=[], work_type=WorkType.OTHER)
        flags = evaluate_flags(paper, context(match_ambiguous=True), services, {})
        severities = [flag.severity for flag in flags]
        assert severities == sorted(severities, key=lambda s: {FlagSeverity.BLOCK: 0, FlagSeverity.WARN: 1, FlagSeverity.INFO: 2}[s])
