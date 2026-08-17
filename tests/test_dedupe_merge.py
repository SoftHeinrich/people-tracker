"""Record linkage: which incoming record is which stored one, and how they combine."""

from __future__ import annotations

from datetime import datetime, timezone

from tracker.models import SourceName, VenueType, WorkType
from tracker.pull.dedupe import MatchTier, find_match
from tracker.pull.merge import merge_paper, venues_conflict
from tracker.store import PaperStore

from conftest import NOW, make_paper


def store_with(*papers) -> PaperStore:
    store = PaperStore(path=None)  # type: ignore[arg-type] - never saved in these tests
    for paper in papers:
        store.upsert(paper)
    return store


class TestDedupe:
    def test_doi_wins_over_everything(self):
        stored = make_paper("Some Title", doi="10.1/x")
        store = store_with(stored)
        incoming = make_paper("A Completely Different Title", doi="10.1/x", year=2030)
        match = find_match(incoming, store)
        assert (match.tier, match.paper_id, match.ambiguous) == (MatchTier.DOI, stored.paper_id, False)

    def test_arxiv_id_matches_the_preprint(self):
        stored = make_paper("Preprint", arxiv_id="2401.00001", work_type=WorkType.PREPRINT)
        match = find_match(make_paper("Preprint", arxiv_id="2401.00001"), store_with(stored))
        assert match.tier is MatchTier.ARXIV

    def test_exact_title_needs_the_same_first_author(self):
        stored = make_paper("Learning Things", authors=["Jane Zhang", "Ada Lovelace"])
        store = store_with(stored)

        same_author = make_paper("Learning Things", authors=["Jane Zhang", "Someone Else"], year=2026)
        assert find_match(same_author, store).tier is MatchTier.TITLE_YEAR

        # A different Zhang with the same title is not accepted as the same paper: the
        # decisive tier declines, and the fuzzy tier only flags it for verification.
        other_author = make_paper("Learning Things", authors=["Wei Zhang"])
        match = find_match(other_author, store)
        assert match.tier is not MatchTier.TITLE_YEAR
        assert match.ambiguous is True

    def test_a_preprint_folds_into_its_published_version_years_later(self):
        """Three years between the arXiv posting and the journal is ordinary. Counting
        both is how one paper became two in every list and every brief."""
        published = make_paper(
            "Smoothed Analysis of the 2-Opt Heuristic",
            authors=["Marvin Kunnemann", "Bodo Manthey"],
            year=2025,
            doi="10.1007/s00453-025-01335-7",
            work_type=WorkType.JOURNAL_ARTICLE,
        )
        preprint = make_paper(
            "Smoothed Analysis of the 2-Opt Heuristic",
            authors=["Marvin Kunnemann", "Bodo Manthey"],
            year=2022,
            arxiv_id="2208.00001",
            work_type=WorkType.PREPRINT,
        )
        match = find_match(preprint, store_with(published))
        assert (match.tier, match.paper_id) == (MatchTier.VERSION, published.paper_id)

    def test_two_published_versions_of_one_title_stay_apart(self):
        """A conference paper and its extended journal version are two publications."""
        conference = make_paper("Coverability in VASS Revisited", authors=["Marvin Kunnemann"], year=2023, doi="10.1/icalp")
        journal = make_paper("Coverability in VASS Revisited", authors=["Marvin Kunnemann"], year=2025, doi="10.1/jacm")
        assert find_match(journal, store_with(conference)).tier is not MatchTier.VERSION

    def test_a_sole_author_record_still_finds_its_paper(self):
        """ORCID work summaries list only the profile owner. Requiring the *first* author
        to match left those records behind as one-author phantoms."""
        full = make_paper("Towards Diverse Behaviors", authors=["Xiaogang Jia", "Rudolf Lioutikov"], year=2024)
        sparse = make_paper("Towards Diverse Behaviors", authors=["Rudolf Lioutikov"], year=2023)
        assert find_match(sparse, store_with(full)).tier is MatchTier.TITLE_YEAR

    def test_latex_and_unicode_spellings_of_one_title_collapse(self):
        stored = make_paper(r"On $\alpha$-Convergence of Müller Nets")
        incoming = make_paper("On α-Convergence of Muller Nets")
        assert find_match(incoming, store_with(stored)).tier is MatchTier.TITLE_YEAR

    def test_fuzzy_matches_are_flagged_never_decided_silently(self):
        stored = make_paper("Deep Learning for Protein Folding Prediction")
        incoming = make_paper("Deep Learning for Protein Folding Predictions")
        match = find_match(incoming, store_with(stored))
        assert match.tier is MatchTier.FUZZY
        assert match.ambiguous is True
        assert match.paper_id == stored.paper_id

    def test_fuzzy_requires_a_shared_author(self):
        stored = make_paper("Deep Learning for Protein Folding Prediction", authors=["Someone Entirely Else"])
        incoming = make_paper("Deep Learning for Protein Folding Predictions", authors=["Jane Zhang"])
        assert find_match(incoming, store_with(stored)).paper_id is None

    def test_empty_store_is_never_a_match(self):
        assert find_match(make_paper("Anything"), store_with()).tier is MatchTier.NONE


class TestMerge:
    def test_a_preprint_and_its_publication_merge_the_same_way_in_either_order(self):
        """Fetch order is an accident of scheduling; the record must not depend on it.
        Merging the preprint in second used to leave the published year, and merging it
        in first used to leave CoRR as the venue."""
        preprint = make_paper(
            "Smoothed Analysis",
            source=SourceName.ARXIV,
            year=2022,
            arxiv_id="2208.00001",
            work_type=WorkType.PREPRINT,
            venue="CoRR",
            venue_type=VenueType.PREPRINT_SERVER,
        )
        published = make_paper("Smoothed Analysis", source=SourceName.CROSSREF, year=2025, doi="10.1/x")

        forward = merge_paper(preprint, published, now=NOW).paper
        backward = merge_paper(published, preprint, now=NOW).paper
        for paper in (forward, backward):
            assert (paper.work_type, paper.year, paper.venue.name) == (WorkType.JOURNAL_ARTICLE, 2025, "Journal of Testing")
            # The posting is kept as a version, and its id stays reachable so the next
            # arXiv pull matches this record instead of re-creating the preprint.
            assert paper.ids.arxiv_id == "2208.00001"
            assert len(paper.versions) == 1

    def test_higher_precedence_source_wins_and_provenance_records_it(self):
        openalex = make_paper("Paper", source=SourceName.OPENALEX, venue="J. Test.", doi="10.1/x")
        crossref = make_paper("Paper", source=SourceName.CROSSREF, venue="Journal of Testing", doi="10.1/x")

        outcome = merge_paper(openalex, crossref, now=NOW)
        assert outcome.paper.venue.name == "Journal of Testing"
        assert outcome.paper.field_provenance["venue"] == "crossref"
        assert "venue" in outcome.changed_fields

    def test_lower_precedence_source_cannot_overwrite_crossref(self):
        crossref = make_paper("Paper", source=SourceName.CROSSREF, venue="Journal of Testing", doi="10.1/x")
        arxiv = make_paper("Paper", source=SourceName.ARXIV, venue="arXiv", doi="10.1/x")

        outcome = merge_paper(crossref, arxiv, now=NOW)
        assert outcome.paper.venue.name == "Journal of Testing"

    def test_missing_fields_are_filled_from_any_source(self):
        thin = make_paper("Paper", source=SourceName.ORCID, venue=None, doi="10.1/x")
        thin.abstract = None
        rich = make_paper("Paper", source=SourceName.SEMANTIC_SCHOLAR, venue="Journal of Testing", doi="10.1/x")
        rich.abstract = "We show things."

        outcome = merge_paper(thin, rich, now=NOW)
        assert outcome.paper.abstract == "We show things."
        assert outcome.paper.venue.name == "Journal of Testing"

    def test_preprint_becomes_a_version_of_the_published_paper(self):
        published = make_paper("Paper", source=SourceName.CROSSREF, doi="10.1/x", work_type=WorkType.JOURNAL_ARTICLE)
        preprint = make_paper("Paper", source=SourceName.ARXIV, arxiv_id="2401.00001", work_type=WorkType.PREPRINT, venue="arXiv")

        outcome = merge_paper(published, preprint, now=NOW)
        assert outcome.paper.work_type is WorkType.JOURNAL_ARTICLE
        assert [version.ids.arxiv_id for version in outcome.paper.versions] == ["2401.00001"]
        assert outcome.paper.ids.arxiv_id == "2401.00001"

    def test_publication_promotes_a_stored_preprint(self):
        preprint = make_paper("Paper", source=SourceName.ARXIV, arxiv_id="2401.00001", work_type=WorkType.PREPRINT, venue="arXiv")
        published = make_paper("Paper", source=SourceName.CROSSREF, doi="10.1/x", work_type=WorkType.JOURNAL_ARTICLE)

        outcome = merge_paper(preprint, published, now=NOW)
        assert outcome.paper.work_type is WorkType.JOURNAL_ARTICLE
        assert outcome.paper.versions, "the preprint should be kept as a version"

    def test_paper_id_is_stable_even_when_a_doi_arrives_later(self):
        hashed = make_paper("Paper", source=SourceName.ARXIV, arxiv_id="2401.00001")
        assert hashed.paper_id.startswith("arxiv:")
        outcome = merge_paper(hashed, make_paper("Paper", source=SourceName.CROSSREF, doi="10.1/x"), now=NOW)
        assert outcome.paper.paper_id == hashed.paper_id
        assert outcome.paper.ids.doi == "10.1/x"

    def test_topics_accumulate_across_sources(self):
        from tracker.models import Topic

        left = make_paper("Paper", source=SourceName.OPENALEX, doi="10.1/x")
        left.topics = [Topic(label="Machine Learning", source=SourceName.OPENALEX)]
        right = make_paper("Paper", source=SourceName.SEMANTIC_SCHOLAR, doi="10.1/x")
        right.topics = [Topic(label="machine learning", source=SourceName.SEMANTIC_SCHOLAR), Topic(label="Biology", source=SourceName.SEMANTIC_SCHOLAR)]

        outcome = merge_paper(left, right, now=NOW)
        assert [topic.label for topic in outcome.paper.topics] == ["Machine Learning", "Biology"]

    def test_tracked_researchers_are_unioned(self):
        left = make_paper("Paper", doi="10.1/x", tracked_for=["jane"])
        right = make_paper("Paper", doi="10.1/x", tracked_for=["ada"])
        assert merge_paper(left, right, now=NOW).paper.tracked_for == ["ada", "jane"]


class TestConflictDetection:
    def test_year_disagreement_is_reported(self):
        left = make_paper("Paper", doi="10.1/x", year=2020)
        right = make_paper("Paper", source=SourceName.CROSSREF, doi="10.1/x", year=2024)
        assert any("year disagreement" in conflict for conflict in merge_paper(left, right, now=NOW).conflicts)

    def test_author_count_disagreement_ignores_single_author_stubs(self):
        stub = make_paper("Paper", doi="10.1/x", authors=["Jane Zhang"], source=SourceName.ORCID)
        full = make_paper("Paper", doi="10.1/x", authors=[f"Author {i}" for i in range(13)], source=SourceName.CROSSREF)
        assert merge_paper(stub, full, now=NOW).conflicts == []

    def test_real_author_disagreement_is_reported(self):
        left = make_paper("Paper", doi="10.1/x", authors=["A One", "B Two"])
        right = make_paper("Paper", doi="10.1/x", authors=[f"Author {i}" for i in range(9)], source=SourceName.CROSSREF)
        assert any("author count" in conflict for conflict in merge_paper(left, right, now=NOW).conflicts)


class TestVenueComparison:
    def test_preprint_server_against_a_journal_is_not_a_conflict(self):
        from tracker.models import Venue

        assert not venues_conflict(
            Venue(name="CoRR", type=VenueType.PREPRINT_SERVER),
            Venue(name="Transactions on Machine Learning Research", type=VenueType.JOURNAL),
        )

    def test_acronym_against_full_name_is_not_a_conflict(self):
        from tracker.models import Venue

        assert not venues_conflict(
            Venue(name="AAAI", type=VenueType.CONFERENCE),
            Venue(name="Proceedings of the AAAI Conference on Artificial Intelligence", type=VenueType.CONFERENCE),
        )

    def test_dotted_abbreviation_against_expansion_is_not_a_conflict(self):
        from tracker.models import Venue

        assert not venues_conflict(
            Venue(name="Trans. Mach. Learn. Res.", type=VenueType.JOURNAL),
            Venue(name="Transactions on Machine Learning Research", type=VenueType.JOURNAL),
        )

    def test_genuinely_different_venues_do_conflict(self):
        from tracker.models import Venue

        assert venues_conflict(
            Venue(name="Nature", type=VenueType.JOURNAL),
            Venue(name="Journal of Testing", type=VenueType.JOURNAL),
        )


class TestConflictSuppression:
    """Cases that look like disagreements but are just sources describing one paper."""

    def test_a_preprint_and_its_later_publication_do_not_conflict_on_year(self):
        preprint = make_paper("Paper", source=SourceName.ARXIV, arxiv_id="1901.00001", year=2019, work_type=WorkType.PREPRINT, venue="arXiv", venue_type=VenueType.PREPRINT_SERVER)
        published = make_paper("Paper", source=SourceName.CROSSREF, doi="10.1/x", year=2022)
        assert merge_paper(preprint, published, now=NOW).conflicts == []

    def test_truncated_long_author_lists_do_not_conflict(self):
        dblp = make_paper("Big Paper", doi="10.1/x", authors=[f"Author {i}" for i in range(34)], source=SourceName.DBLP)
        arxiv = make_paper("Big Paper", doi="10.1/x", authors=[f"Author {i}" for i in range(92)], source=SourceName.ARXIV)
        assert merge_paper(dblp, arxiv, now=NOW).conflicts == []

    def test_dblp_volume_suffix_against_the_full_proceedings_title(self):
        from tracker.models import Venue

        assert not venues_conflict(
            Venue(name="ACL (1)", type=VenueType.CONFERENCE),
            Venue(name="Proceedings of the 63rd Annual Meeting of the Association for Computational Linguistics", type=VenueType.CONFERENCE),
        )

    def test_opaque_conference_acronym_against_the_full_title(self):
        from tracker.models import Venue

        assert not venues_conflict(
            Venue(name="BuildSys", type=VenueType.CONFERENCE),
            Venue(name="Proceedings of the 12th ACM International Conference on Systems for Energy-Efficient Buildings", type=VenueType.CONFERENCE),
        )

    def test_the_acronym_is_kept_as_the_short_name(self):
        crossref = make_paper("Paper", doi="10.1/x", source=SourceName.CROSSREF, venue="Proceedings of the 12th ACM International Conference on Systems", venue_type=VenueType.CONFERENCE)
        dblp = make_paper("Paper", doi="10.1/x", source=SourceName.DBLP, venue="BuildSys", venue_type=VenueType.CONFERENCE)
        merged = merge_paper(crossref, dblp, now=NOW).paper
        assert merged.venue.name.startswith("Proceedings")
        assert merged.venue.short_name == "BUILDSYS"

    def test_two_unrelated_journals_still_conflict(self):
        left = make_paper("Paper", doi="10.1/x", venue="Nature")
        right = make_paper("Paper", doi="10.1/x", venue="Journal of Testing", source=SourceName.DBLP)
        assert any("venue disagreement" in c for c in merge_paper(left, right, now=NOW).conflicts)


class TestArxivDoi:
    def test_an_arxiv_datacite_doi_is_filed_as_the_arxiv_id(self):
        from tracker.models import PaperIds

        ids = PaperIds(doi="https://doi.org/10.48550/arXiv.2302.00615")
        assert ids.doi is None
        assert ids.arxiv_id == "2302.00615"

    def test_a_real_publisher_doi_is_untouched(self):
        from tracker.models import PaperIds

        assert PaperIds(doi="10.1039/D3DD00002H").doi == "10.1039/d3dd00002h"
