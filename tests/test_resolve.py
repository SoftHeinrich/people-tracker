"""Identity resolution: parsing the input, clustering candidates, and the add flow."""

from __future__ import annotations

import pytest

from tracker.llm import Completion
from tracker.models import ResolutionMethod, SourceName
from tracker.resolve.candidates import Cluster, cluster_candidates, researcher_id_for, same_person
from tracker.resolve.flow import add_researcher
from tracker.resolve.llm import RankingUnavailable, rank_clusters
from tracker.resolve.parse_input import parse_input
from tracker.sources.base import AuthorCandidate, AuthorProfile, Hints, SourceAdapter
from tracker.store import ResearcherStore

from conftest import StubLLM, calls_tool, make_researcher


# --------------------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------------------


class FakeIdentityAdapter(SourceAdapter):
    def __init__(self, source: SourceName, candidates=None, profile=None, url_prefix: str | None = None) -> None:
        super().__init__(http=None)
        self.name = source
        self._candidates = candidates or []
        self._profile = profile
        self._url_prefix = url_prefix

    def parse_url(self, url: str) -> str | None:
        if self._url_prefix and self._url_prefix in url:
            return url.rstrip("/").rsplit("/", 1)[-1]
        return None

    def search_authors(self, name: str, hints: Hints, limit: int = 10):
        return list(self._candidates)

    def fetch_author(self, author_id: str) -> AuthorProfile:
        if self._profile is None:
            raise RuntimeError(f"{self.name} has no profile for {author_id}")
        return self._profile

    def normalize(self, raw):  # pragma: no cover - identity tests never normalize
        return None


def candidate(source: SourceName, author_id: str, name: str, **kwargs) -> AuthorCandidate:
    return AuthorCandidate(source=source, author_id=author_id, display_name=name, **kwargs)


class RecordingPrompter:
    def __init__(self, choice: int | None = 0, answer: str = "", confirm: bool = True) -> None:
        self.said: list[str] = []
        self.questions: list[str] = []
        self.choice = choice
        self.answer = answer
        self._confirm = confirm

    def say(self, message: str) -> None:
        self.said.append(message)

    def choose(self, question: str, options: list[str], allow_abort: bool = True) -> int | None:
        self.questions.append(question)
        self.options = options
        return self.choice

    def ask(self, question: str) -> str:
        self.questions.append(question)
        return self.answer

    def confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self._confirm


# --------------------------------------------------------------------------------------
# Input parsing
# --------------------------------------------------------------------------------------


class TestParseInput:
    def test_bare_orcid(self):
        parsed = parse_input("0000-0002-1825-0097")
        assert (parsed.source, parsed.author_id, parsed.is_direct) == (SourceName.ORCID, "0000-0002-1825-0097", True)

    def test_orcid_url_via_the_adapter(self):
        adapters = {SourceName.ORCID: FakeIdentityAdapter(SourceName.ORCID, url_prefix="orcid.org")}
        parsed = parse_input("https://orcid.org/0000-0002-1825-0097", adapters=adapters)
        assert parsed.source is SourceName.ORCID
        assert parsed.hints.orcid == "0000-0002-1825-0097"

    def test_bare_openalex_id(self):
        assert parse_input("A5086198262").author_id == "A5086198262"

    def test_plain_name(self):
        parsed = parse_input("Jane Zhang")
        assert (parsed.name, parsed.is_direct) == ("Jane Zhang", False)

    def test_name_with_an_affiliation_hint(self):
        parsed = parse_input("Jane Zhang, KIT")
        assert (parsed.name, parsed.hints.affiliation) == ("Jane Zhang", "KIT")

    def test_inverted_name_is_not_read_as_a_hint(self):
        parsed = parse_input("Zhang, Jane")
        assert (parsed.name, parsed.hints.affiliation) == ("Jane Zhang", None)

    def test_google_scholar_is_refused_with_a_reason(self):
        parsed = parse_input("https://scholar.google.com/citations?user=abc", adapters={})
        assert parsed.is_direct is False
        assert "not a supported source" in parsed.note

    def test_an_unknown_link_falls_back_to_a_name_search(self):
        parsed = parse_input("https://example.edu/~jzhang/", adapters={})
        assert parsed.hints.homepage == "https://example.edu/~jzhang/"
        assert "searching by name" in parsed.note


# --------------------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------------------


class TestClustering:
    def test_a_shared_orcid_is_decisive(self):
        left = candidate(SourceName.OPENALEX, "A1", "J. Zhang", orcid="0000-0002-1825-0097")
        right = candidate(SourceName.DBLP, "56/1", "Jane Zhang", orcid="0000-0002-1825-0097")
        assert same_person(left, right)
        assert len(cluster_candidates([left, right])) == 1

    def test_different_orcids_are_different_people_whatever_the_name(self):
        left = candidate(SourceName.OPENALEX, "A1", "Jane Zhang", orcid="0000-0002-1825-0097")
        right = candidate(SourceName.DBLP, "56/1", "Jane Zhang", orcid="0000-0001-5109-3700")
        assert not same_person(left, right)

    def test_two_shared_dois_are_enough(self):
        left = candidate(SourceName.OPENALEX, "A1", "J. Zhang", sample_dois=["10.1/a", "10.1/b", "10.1/c"])
        right = candidate(SourceName.SEMANTIC_SCHOLAR, "9", "Jane Zhang", sample_dois=["10.1/b", "10.1/c"])
        assert same_person(left, right)

    def test_one_shared_doi_is_not(self):
        left = candidate(SourceName.OPENALEX, "A1", "J. Zhang", sample_dois=["10.1/a"])
        right = candidate(SourceName.SEMANTIC_SCHOLAR, "9", "Jane Zhang", sample_dois=["10.1/a"])
        assert not same_person(left, right)

    def test_same_name_and_affiliation_clusters(self):
        left = candidate(SourceName.OPENALEX, "A1", "Jane Zhang", affiliations=["Karlsruhe Institute of Technology"])
        right = candidate(SourceName.DBLP, "56/1", "Jane Zhang", affiliations=["Karlsruhe Inst. of Technology, Germany"])
        assert same_person(left, right)

    def test_same_name_at_different_places_stays_separate(self):
        left = candidate(SourceName.OPENALEX, "A1", "Wei Zhang", affiliations=["Tsinghua University"])
        right = candidate(SourceName.OPENALEX, "A2", "Wei Zhang", affiliations=["Karlsruhe Institute of Technology"])
        clusters = cluster_candidates([left, right])
        assert len(clusters) == 2, "two people with one name must not be merged"

    def test_clusters_expose_the_ids_a_researcher_record_needs(self):
        cluster = Cluster(
            members=[
                candidate(SourceName.OPENALEX, "A1", "Jane Zhang", orcid="0000-0002-1825-0097"),
                candidate(SourceName.DBLP, "56/1", "Jane Zhang"),
            ]
        )
        ids = cluster.ids()
        assert (ids.openalex, ids.dblp, ids.orcid) == ("A1", "56/1", "0000-0002-1825-0097")

    def test_researcher_ids_are_readable_and_unique(self):
        cluster = Cluster(members=[candidate(SourceName.OPENALEX, "A1", "Jane Zhang", affiliations=["Karlsruhe Institute of Technology"])])
        first = researcher_id_for(cluster, set())
        assert first == "jane-zhang-kit"
        assert researcher_id_for(cluster, {first}) == "jane-zhang-kit-2"


# --------------------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------------------


class TestRanking:
    def test_indices_outside_the_candidate_set_are_discarded(self, settings):
        clusters = [Cluster(members=[candidate(SourceName.OPENALEX, "A1", "Jane Zhang")])]
        client = StubLLM(
            calls_tool(
                "rank_candidates",
                {
                    "ranked": [
                        {"cluster_index": 5, "confidence": 0.99, "reasoning": "invented"},
                        {"cluster_index": 0, "confidence": 0.8, "reasoning": "real"},
                    ]
                },
            )
        )

        ranking = rank_clusters(clusters, "Jane Zhang", Hints(), settings, client=client)
        assert [entry.cluster_index for entry in ranking.ranked] == [0]

    def test_a_response_without_a_tool_call_is_unavailable_not_empty(self, settings):
        client = StubLLM(Completion(text="I think it's the first one"))
        with pytest.raises(RankingUnavailable):
            rank_clusters([Cluster(members=[candidate(SourceName.OPENALEX, "A1", "X")])], "X", Hints(), settings, client=client)

    def test_no_key_is_unavailable_rather_than_a_crash(self, settings):
        with pytest.raises(RankingUnavailable, match="no model key"):
            rank_clusters([Cluster(members=[candidate(SourceName.OPENALEX, "A1", "X")])], "X", Hints(), settings)


# --------------------------------------------------------------------------------------
# The add flow
# --------------------------------------------------------------------------------------


class TestAddFlow:
    def test_a_profile_link_resolves_without_a_model(self, settings):
        profile = AuthorProfile(
            source=SourceName.ORCID,
            author_id="0000-0002-1825-0097",
            display_name="Jane Zhang",
            affiliations=["Karlsruhe Institute of Technology"],
            orcid="0000-0002-1825-0097",
        )
        adapters = {SourceName.ORCID: FakeIdentityAdapter(SourceName.ORCID, profile=profile, url_prefix="orcid.org")}
        store = ResearcherStore(settings.researchers_path)
        prompter = RecordingPrompter()

        outcome = add_researcher(
            "https://orcid.org/0000-0002-1825-0097",
            adapters=adapters,
            researchers=store,
            settings=settings,
            prompter=prompter,
        )

        assert outcome.researcher is not None
        assert outcome.researcher.resolution.method is ResolutionMethod.URL
        assert outcome.researcher.resolution.confidence == 1.0
        assert outcome.researcher.ids.orcid == "0000-0002-1825-0097"
        # The arXiv query is derived so that the pull can search that source too.
        assert outcome.researcher.ids.arxiv_author_query == "Jane Zhang"
        assert store.get(outcome.researcher.researcher_id) is not None

    def test_the_user_choice_wins_over_the_search_order(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeIdentityAdapter(
                SourceName.OPENALEX,
                candidates=[
                    candidate(SourceName.OPENALEX, "A1", "Wei Zhang", affiliations=["Tsinghua University"], works_count=300),
                    candidate(SourceName.OPENALEX, "A2", "Wei Zhang", affiliations=["Karlsruhe Institute of Technology"], works_count=20),
                ],
            )
        }
        store = ResearcherStore(settings.researchers_path)
        prompter = RecordingPrompter(choice=1)  # the smaller, second candidate

        outcome = add_researcher("Wei Zhang", adapters=adapters, researchers=store, settings=settings, prompter=prompter)

        assert outcome.researcher.ids.openalex == "A2"
        assert "Which of these" in prompter.questions[0]
        assert len(prompter.options) == 2, "both distinct people must be offered"

    def test_aborting_writes_nothing(self, settings):
        adapters = {
            SourceName.OPENALEX: FakeIdentityAdapter(
                SourceName.OPENALEX, candidates=[candidate(SourceName.OPENALEX, "A1", "Jane Zhang")]
            )
        }
        store = ResearcherStore(settings.researchers_path)
        outcome = add_researcher(
            "Jane Zhang", adapters=adapters, researchers=store, settings=settings, prompter=RecordingPrompter(choice=None)
        )
        assert outcome.aborted is True
        assert len(store) == 0
        assert not settings.researchers_path.exists()

    def test_adding_the_same_person_twice_updates_instead_of_duplicating(self, settings):
        profile = AuthorProfile(
            source=SourceName.ORCID,
            author_id="0000-0002-1825-0097",
            display_name="Jane Zhang",
            orcid="0000-0002-1825-0097",
        )
        adapters = {SourceName.ORCID: FakeIdentityAdapter(SourceName.ORCID, profile=profile, url_prefix="orcid.org")}
        store = ResearcherStore(settings.researchers_path)
        existing = make_researcher("jane-zhang", display_name="Jane Zhang", openalex=None, orcid="0000-0002-1825-0097")
        store.upsert(existing)

        outcome = add_researcher(
            "https://orcid.org/0000-0002-1825-0097",
            adapters=adapters,
            researchers=store,
            settings=settings,
            prompter=RecordingPrompter(),
        )

        assert outcome.researcher is None
        assert outcome.existing.researcher_id == "jane-zhang"
        assert len(store) == 1

    def test_no_candidates_is_reported_rather_than_guessed(self, settings):
        adapters = {SourceName.OPENALEX: FakeIdentityAdapter(SourceName.OPENALEX, candidates=[])}
        store = ResearcherStore(settings.researchers_path)
        outcome = add_researcher(
            "Nobody At All", adapters=adapters, researchers=store, settings=settings, prompter=RecordingPrompter()
        )
        assert outcome.aborted is True
        assert len(store) == 0


# --------------------------------------------------------------------------------------
# Backfill: filling in the sources a seed did not carry
# --------------------------------------------------------------------------------------


class TestBackfill:
    """A curated list keyed on DBLP pids is the common case, so the order these lookups
    run in decides whether the primary discovery source is reachable at all."""

    class _Orcid(FakeIdentityAdapter):
        def __init__(self) -> None:
            super().__init__(SourceName.ORCID)

        def search_authors(self, name, hints, limit=10):
            return [
                AuthorCandidate(
                    source=SourceName.ORCID,
                    author_id="0000-0002-9672-3291",
                    display_name="Bernhard Beckert",
                    affiliations=["Karlsruhe Institute of Technology"],
                    orcid="0000-0002-9672-3291",
                )
            ]

    class _OpenAlex(FakeIdentityAdapter):
        def __init__(self) -> None:
            super().__init__(SourceName.OPENALEX)
            self.looked_up: list[str] = []

        def fetch_author(self, author_id: str) -> AuthorProfile:
            self.looked_up.append(author_id)
            return AuthorProfile(
                source=SourceName.OPENALEX,
                author_id="A5044249922",
                display_name="Bernhard Beckert",
                affiliations=["Karlsruhe Institute of Technology"],
                orcid=author_id,
            )

    def seed(self) -> Cluster:
        return Cluster(
            members=[
                candidate(
                    SourceName.DBLP,
                    "b/BBeckert",
                    "Bernhard Beckert",
                    affiliations=["Karlsruhe Institute of Technology"],
                )
            ]
        )

    def test_an_orcid_found_here_is_used_to_reach_openalex(self):
        """The seed carries no ORCID; the ORCID search finds one; OpenAlex must then be
        looked up from it rather than skipped because it was absent a moment earlier."""
        from tracker.resolve.candidates import backfill_ids

        openalex = self._OpenAlex()
        cluster = self.seed()
        notes = backfill_ids(cluster, {SourceName.ORCID: self._Orcid(), SourceName.OPENALEX: openalex}, Hints())

        assert openalex.looked_up == ["0000-0002-9672-3291"]
        assert cluster.ids().openalex == "A5044249922"
        assert any("openalex resolved from orcid" in note for note in notes)

    def test_openalex_is_searched_even_without_an_orcid(self):
        """Primary discovery cannot depend on the person happening to have an ORCID."""
        from tracker.resolve.candidates import backfill_ids

        class Searchable(FakeIdentityAdapter):
            def __init__(self) -> None:
                super().__init__(SourceName.OPENALEX)

            def search_authors(self, name, hints, limit=10):
                return [
                    AuthorCandidate(
                        source=SourceName.OPENALEX,
                        author_id="A777",
                        display_name="Bernhard Beckert",
                        affiliations=["Karlsruhe Institute of Technology, Germany"],
                    )
                ]

        cluster = self.seed()
        backfill_ids(cluster, {SourceName.OPENALEX: Searchable()}, Hints())
        assert cluster.ids().openalex == "A777"

    def test_a_source_that_could_not_be_corroborated_says_so(self):
        from tracker.resolve.candidates import backfill_ids

        class Unrelated(FakeIdentityAdapter):
            def __init__(self) -> None:
                super().__init__(SourceName.OPENALEX)

            def search_authors(self, name, hints, limit=10):
                return [
                    AuthorCandidate(
                        source=SourceName.OPENALEX,
                        author_id="A999",
                        display_name="Bernard Beckett",
                        affiliations=["University of Auckland"],
                    )
                ]

        cluster = self.seed()
        notes = backfill_ids(cluster, {SourceName.OPENALEX: Unrelated()}, Hints())
        assert cluster.ids().openalex is None
        assert any("no candidate corroborated" in note for note in notes)
