"""Updating one researcher, and briefing on one researcher or one period.

Both are what a user asks for after the watchlist exists: "her ORCID is filled in now",
"add him to the ESS group", "what did the group publish in 2025". The tests below are
mostly about the boundaries — what an update refuses to overwrite, and which papers a
window does and does not contain.
"""

from __future__ import annotations

from datetime import date

import pytest

from tracker.models import SourceName
from tracker.pull.pipeline import PullServices
from tracker.report import build_brief, render_brief
from tracker.resolve.update import UpdateError, update_researcher
from tracker.sources.base import AuthorProfile
from tracker.store import PaperStore, ResearcherStore, StateStore

from conftest import FakeAdapter, make_paper, make_researcher
from test_resolve import FakeIdentityAdapter


@pytest.fixture
def services(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    jane = make_researcher("jane", display_name="Jane Zhang", openalex="A123")
    jane.groups = ["round-one"]
    ada = make_researcher("ada", display_name="Ada Lovelace", openalex="A456")
    ada.groups = ["round-one"]
    researchers.upsert(jane)
    researchers.upsert(ada)
    researchers.save()

    papers = PaperStore(settings.papers_path)
    papers.upsert(make_paper("A Result From Spring", year=2025, doi="10.1/a", tracked_for=["jane"]))
    papers.upsert(make_paper("A Result From Long Ago", year=2019, doi="10.1/b", tracked_for=["jane"]))
    papers.upsert(make_paper("Notes On The Analytical Engine", year=2025, doi="10.1/c", tracked_for=["ada"]))
    papers.save()

    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type]
        papers=papers,
        researchers=researchers,
        state=StateStore(settings.state_path),
        adapters={SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX)},
    )


def identity_adapters(*, orcid: str | None = None, openalex_id: str = "A123") -> dict:
    """Sources that answer a profile lookup, as the refresh path needs."""
    openalex = FakeIdentityAdapter(
        SourceName.OPENALEX,
        profile=AuthorProfile(
            source=SourceName.OPENALEX,
            author_id=openalex_id,
            display_name="Jane Zhang",
            alternate_names=["J. Zhang"],
            affiliations=["Karlsruhe Institute of Technology"],
            orcid=orcid,
        ),
    )
    return {SourceName.OPENALEX: openalex}


# --------------------------------------------------------------------------------------
# update_researcher
# --------------------------------------------------------------------------------------


class TestUpdate:
    def test_an_id_that_cannot_be_looked_up_can_still_be_stated(self, services):
        jane = services.researchers.get("jane")
        result = update_researcher(
            jane, researchers=services.researchers, set_ids={"kitopen": "p3037.105"}
        )
        assert result.changed
        assert "ids.kitopen: - -> p3037.105" in result.changes
        assert ResearcherStore.load(services.settings.researchers_path).get("jane").ids.kitopen == "p3037.105"

    def test_a_refresh_fills_in_a_missing_id(self, services):
        jane = services.researchers.get("jane")
        result = update_researcher(
            jane,
            researchers=services.researchers,
            adapters=identity_adapters(orcid="0000-0002-1825-0097"),
            refresh_ids=True,
        )
        assert result.refreshed
        assert jane.ids.orcid == "0000-0002-1825-0097"
        assert any(change.startswith("ids.orcid") for change in result.changes)

    def test_a_refresh_reports_a_different_id_instead_of_overwriting_it(self, services):
        jane = services.researchers.get("jane")
        result = update_researcher(
            jane,
            researchers=services.researchers,
            adapters=identity_adapters(openalex_id="A999"),
            refresh_ids=True,
        )
        assert jane.ids.openalex == "A123", "the stored id must survive"
        assert result.conflicts and "A999" in result.conflicts[0]

    def test_a_refresh_with_nothing_to_look_up_by_says_so(self, services):
        jane = services.researchers.get("jane")
        jane.ids.openalex = None
        result = update_researcher(
            jane, researchers=services.researchers, adapters={}, refresh_ids=True
        )
        assert not result.refreshed
        assert "no id to look this person up by" in result.notes[0]

    def test_a_dead_source_is_a_note_not_a_failure(self, services):
        jane = services.researchers.get("jane")
        result = update_researcher(
            jane,
            researchers=services.researchers,
            adapters={SourceName.OPENALEX: FakeIdentityAdapter(SourceName.OPENALEX)},  # no profile
            refresh_ids=True,
        )
        assert not result.refreshed
        assert any("lookup failed" in note for note in result.notes)

    def test_groups_are_added_and_removed(self, services):
        jane = services.researchers.get("jane")
        result = update_researcher(
            jane,
            researchers=services.researchers,
            add_groups=["ess"],
            remove_groups=["round-one"],
        )
        assert jane.groups == ["ess"]
        assert result.changes == ["groups: + ess", "groups: - round-one"]

    def test_a_renamed_person_keeps_the_old_name_as_a_variant(self, services):
        jane = services.researchers.get("jane")
        update_researcher(jane, researchers=services.researchers, display_name="Jane Zhang-Meier")
        assert jane.display_name == "Jane Zhang-Meier"
        assert "Jane Zhang" in jane.name_variants

    def test_an_unknown_id_field_is_refused_before_anything_is_written(self, services):
        jane = services.researchers.get("jane")
        with pytest.raises(UpdateError, match="unknown id field"):
            update_researcher(
                jane,
                researchers=services.researchers,
                set_ids={"scopus": "123"},
                add_groups=["ess"],
            )
        assert jane.groups == ["round-one"], "the valid part must not be applied either"

    def test_an_unknown_status_is_refused(self, services):
        with pytest.raises(UpdateError, match="unknown status"):
            update_researcher(services.researchers.get("jane"), researchers=services.researchers, status="asleep")

    def test_a_no_op_writes_nothing_and_says_it_was_already_true(self, services):
        jane = services.researchers.get("jane")
        before = services.settings.researchers_path.read_text()
        result = update_researcher(
            jane, researchers=services.researchers, add_groups=["round-one"], set_ids={"openalex": "A123"}
        )
        assert not result.changed
        assert result.already_correct == ["ids.openalex is already A123", "groups are already ['round-one']"]
        assert services.settings.researchers_path.read_text() == before

    def test_what_changed_is_recorded_on_the_record(self, services):
        jane = services.researchers.get("jane")
        update_researcher(jane, researchers=services.researchers, affiliation="KIT")
        assert any("updated" in line and "KIT" in line for line in jane.resolution.evidence)


# --------------------------------------------------------------------------------------
# brief
# --------------------------------------------------------------------------------------


class TestBrief:
    def test_one_researcher_in_one_year(self, services):
        brief = build_brief(
            services.papers,
            services.researchers,
            researcher_id="jane",
            start=date(2025, 1, 1),
            end=date(2025, 12, 31),
        )
        assert [paper.title for paper in brief.papers] == ["A Result From Spring"]
        assert brief.corpus_size == 2, "the window narrows the answer, not the denominator"
        assert brief.by_year() == {2025: 1}

    def test_a_year_only_record_is_not_dropped_by_a_window(self, services):
        paper = make_paper("Undated Chapter", year=2025, doi="10.1/undated", tracked_for=["jane"])
        paper.publication_date = None
        services.papers.upsert(paper)
        brief = build_brief(
            services.papers, services.researchers, researcher_id="jane", start=date(2025, 1, 1), end=date(2025, 12, 31)
        )
        assert "Undated Chapter" in [p.title for p in brief.papers]

    def test_a_group_brief_covers_everyone_in_it(self, services):
        brief = build_brief(services.papers, services.researchers, group="round-one", start=date(2025, 1, 1))
        assert brief.total == 2
        assert sorted(brief.researcher_ids) == ["ada", "jane"]
        assert brief.scope == "group:round-one"

    def test_the_breakdowns_answer_the_follow_up_questions(self, services):
        brief = build_brief(services.papers, services.researchers, researcher_id="jane")
        assert brief.by_work_type() == {"journal-article": 2}
        assert brief.by_venue() == {"Journal of Testing": 2}
        assert brief.by_source() == {"openalex": 2}
        assert brief.citations() == 6
        # Ada is on the watchlist too, but not in this scope, so she is Jane's coauthor
        # here. Jane herself is not her own coauthor, even on records no pull has stamped.
        assert brief.coauthors() == {"Ada Lovelace": 2}

    def test_a_window_reports_what_was_first_seen_inside_it(self, services):
        brief = build_brief(services.papers, services.researchers, researcher_id="jane", start=date(2019, 1, 1))
        assert brief.total == 2
        assert brief.newly_seen == 2, "the fixture papers were all first seen in 2026"

    def test_never_pulled_is_stated_rather_than_read_as_silence(self, services):
        brief = build_brief(services.papers, services.researchers, researcher_id="jane")
        assert brief.last_pull == {"jane": None}
        assert "never pulled: jane" in render_brief(brief, services.researchers)

    def test_a_mistyped_scope_is_an_error_not_an_empty_answer(self, services):
        with pytest.raises(LookupError, match="no researcher 'jame'"):
            build_brief(services.papers, services.researchers, researcher_id="jame")
        with pytest.raises(LookupError, match="group 'nobody'"):
            build_brief(services.papers, services.researchers, group="nobody")

    def test_a_paper_two_tracked_people_share_is_counted_once(self, services):
        shared = make_paper("A Joint Paper", year=2025, doi="10.1/joint", tracked_for=["jane", "ada"])
        services.papers.upsert(shared)
        brief = build_brief(services.papers, services.researchers, group="round-one", start=date(2025, 1, 1))
        assert [paper.title for paper in brief.papers].count("A Joint Paper") == 1

    def test_the_rendered_form_states_the_window_and_the_counts(self, services):
        brief = build_brief(services.papers, services.researchers, researcher_id="jane", start=date(2025, 1, 1))
        text = render_brief(brief, services.researchers)
        assert "jane" in text
        assert "2025-01-01" in text
        assert "papers: 1 of 2 tracked" in text
