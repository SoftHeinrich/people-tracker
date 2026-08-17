"""Bulk import of a curated list (the KiKIT `poeple.yml` format)."""

from __future__ import annotations

import httpx
import pytest

from tracker.models import ResolutionMethod, SourceName
from tracker.resolve.bulk import import_researchers, load_source, parse_kikit
from tracker.sources.base import AuthorProfile
from tracker.store import ResearcherStore

from conftest import make_researcher
from test_resolve import FakeIdentityAdapter

SAMPLE = """
Beckert:
  kit: "p3037.105"
  dblp: "b/BBeckert"
  kikit: True
  ess: False

Hartenstein:
  kit:  "p2525.105"
  dblp: "25/2112"
  kikit: True
  ess: True

Someone:
  kit: "p9999.105"
  kikit: False
  ess: False
"""


NAMES = {"b/BBeckert": "Bernhard Beckert", "25/2112": "Hannes Hartenstein"}


class FakeDblp(FakeIdentityAdapter):
    """Returns a distinct profile per pid, the way DBLP does."""

    def __init__(self, affiliations=None) -> None:
        super().__init__(SourceName.DBLP)
        self.affiliations = affiliations or ["Karlsruhe Institute of Technology, Germany"]

    def fetch_author(self, author_id: str) -> AuthorProfile:
        return AuthorProfile(
            source=SourceName.DBLP,
            author_id=author_id,
            display_name=NAMES.get(author_id, author_id),
            affiliations=list(self.affiliations),
        )


def adapters_for(display_name: str = "", affiliations=None) -> dict:
    return {SourceName.DBLP: FakeDblp(affiliations)}


class TestFetchingTheList:
    """A curated list usually lives in a GitHub repo, so fetching it has to be reliable."""

    def test_a_blob_link_is_fetched_raw(self, httpx_mock):
        httpx_mock.add_response(
            url="https://raw.githubusercontent.com/wadoon/kikit-bibliography/main/poeple.yml",
            text="Beckert:\n  dblp: b/BBeckert\n",
        )
        assert "Beckert" in load_source("https://github.com/wadoon/kikit-bibliography/blob/main/poeple.yml")

    def test_a_rate_limited_raw_host_falls_back_to_the_contents_api(self, httpx_mock):
        """raw.githubusercontent rate-limits by address and takes no key; the API is a
        separate budget serving the same bytes."""
        httpx_mock.add_response(
            url="https://raw.githubusercontent.com/wadoon/kikit-bibliography/main/poeple.yml",
            status_code=429,
        )
        httpx_mock.add_response(
            url="https://api.github.com/repos/wadoon/kikit-bibliography/contents/poeple.yml?ref=main",
            text="Beckert:\n  dblp: b/BBeckert\n",
        )
        assert "Beckert" in load_source("https://github.com/wadoon/kikit-bibliography/blob/main/poeple.yml")

    def test_a_non_github_url_that_fails_is_still_an_error(self, httpx_mock):
        httpx_mock.add_response(url="https://example.org/people.yml", status_code=429)
        with pytest.raises(httpx.HTTPStatusError):
            load_source("https://example.org/people.yml")


class TestParsing:
    def test_ids_flags_and_external_ids_are_separated(self):
        entries = {entry.key: entry for entry in parse_kikit(SAMPLE)}
        # 'kit' is the KITopen person id, which is a source we pull from.
        assert entries["Beckert"].ids == {"dblp": "b/BBeckert", "kit": "p3037.105"}
        assert entries["Beckert"].external_ids == {}
        assert entries["Beckert"].flags == {"kikit": True, "ess": False}
        assert entries["Beckert"].group_labels == ["kikit"]

    def test_every_entry_is_parsed(self):
        assert len(parse_kikit(SAMPLE)) == 3

    def test_an_empty_document_is_not_an_error(self):
        assert parse_kikit("") == []


class TestImport:
    def test_entries_are_resolved_from_their_dblp_pid(self, settings):
        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(
            SAMPLE,
            adapters=adapters_for("Bernhard Beckert"),
            researchers=store,
            only_flag="kikit",
            source_label="poeple.yml",
        )

        assert len(result.added) == 2
        researcher = result.added[0]
        assert researcher.researcher_id == "bernhard-beckert-kit"
        assert researcher.ids.dblp == "b/BBeckert"
        assert researcher.ids.arxiv_author_query == "Bernhard Beckert"
        assert researcher.ids.kitopen == "p3037.105", "an id the list states must survive even without a seed lookup"
        assert researcher.groups == ["kikit"]
        assert researcher.resolution.method is ResolutionMethod.MANUAL
        assert "poeple.yml" in researcher.added_by_input

    def test_the_flag_filter_selects_the_group(self, settings):
        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(
            SAMPLE, adapters=adapters_for("Bernhard Beckert"), researchers=store, only_flag="ess", source_label="list"
        )
        assert len(result.added) == 1

    def test_an_entry_without_a_usable_id_is_skipped_with_a_reason(self, settings):
        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(SAMPLE, adapters=adapters_for(), researchers=store, source_label="list")
        assert ("Someone", "no usable identifier in the list") in result.skipped

    def test_one_failing_lookup_does_not_stop_the_import(self, settings):
        class Exploding(FakeIdentityAdapter):
            def fetch_author(self, author_id: str):
                if author_id == "b/BBeckert":
                    raise RuntimeError("connection reset by peer")
                return AuthorProfile(source=SourceName.DBLP, author_id=author_id, display_name="Hannes Hartenstein")

        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(
            SAMPLE, adapters={SourceName.DBLP: Exploding(SourceName.DBLP)}, researchers=store, only_flag="kikit", source_label="list"
        )
        assert [key for key, _ in result.skipped] == ["Beckert"]
        assert [r.display_name for r in result.added] == ["Hannes Hartenstein"]

    def test_someone_already_tracked_is_updated_not_duplicated(self, settings):
        store = ResearcherStore(settings.researchers_path)
        existing = make_researcher("beckert", display_name="Bernhard Beckert", openalex="A1")
        existing.ids.dblp = "b/BBeckert"
        store.upsert(existing)

        result = import_researchers(
            SAMPLE, adapters=adapters_for("Bernhard Beckert"), researchers=store, only_flag="kikit", source_label="list"
        )
        assert [r.researcher_id for r in result.updated] == ["beckert"]
        assert store.get("beckert").ids.openalex == "A1", "existing ids must survive the import"
        assert len(store) == 2

    def test_the_simple_format_covers_any_other_group(self, settings):
        from tracker.resolve.bulk import parse_simple

        text = """
        - name: Jane Zhang
          dblp: b/BBeckert
          affiliation: Some Other University
          groups: [robotics-lab]
          lab_page: https://example.org/jane
        """
        entry = parse_simple(text)[0]
        assert entry.ids == {"dblp": "b/BBeckert"}
        assert entry.external_ids == {"lab_page": "https://example.org/jane"}
        assert entry.groups == ["robotics-lab"]

        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(
            text, adapters=adapters_for(), researchers=store, source_format="simple", source_label="lab.yml"
        )
        assert result.added[0].groups == ["robotics-lab"]

    def test_a_group_can_be_forced_for_the_whole_import(self, settings):
        store = ResearcherStore(settings.researchers_path)
        result = import_researchers(
            SAMPLE, adapters=adapters_for(), researchers=store, only_flag="kikit", group="round-one", source_label="list"
        )
        assert all("round-one" in r.groups for r in result.added)

    def test_the_import_is_written_to_disk(self, settings):
        store = ResearcherStore(settings.researchers_path)
        import_researchers(SAMPLE, adapters=adapters_for("Bernhard Beckert"), researchers=store, only_flag="kikit", source_label="list")
        assert ResearcherStore.load(settings.researchers_path).all()


class TestCoverage:
    """The reporting view: which sources and collections have each paper."""

    def test_presence_and_gaps_per_source(self, settings):
        from tracker import coverage as coverage_module
        from tracker.models import SourceName
        from tracker.store import PaperStore

        from conftest import make_paper

        researchers = ResearcherStore(settings.researchers_path)
        person = make_researcher("jane", openalex="A123")
        person.ids.kitopen = "p1.105"
        person.groups = ["round-one"]
        researchers.upsert(person)

        papers = PaperStore(settings.papers_path)
        everywhere = make_paper("Filed Everywhere", doi="10.1/a", tracked_for=["jane"], source=SourceName.OPENALEX)
        everywhere.sources.append(
            make_paper("Filed Everywhere", doi="10.1/a", source=SourceName.KITOPEN).sources[0]
        )
        everywhere.collections = ["kitopen:kikit"]
        unfiled = make_paper("Missing From The Repository", doi="10.1/b", tracked_for=["jane"], source=SourceName.OPENALEX)
        papers.upsert(everywhere)
        papers.upsert(unfiled)

        entries = coverage_module.collect(papers, researchers, group="round-one")
        assert len(entries) == 1
        entry = entries[0]
        assert entry.count(SourceName.OPENALEX) == 2
        assert entry.count(SourceName.KITOPEN) == 1
        assert [row.paper.title for row in entry.missing_from(SourceName.KITOPEN)] == ["Missing From The Repository"]
        assert coverage_module.all_collections(entries) == ["kitopen:kikit"]

    def test_a_different_group_is_not_included(self, settings):
        from tracker import coverage as coverage_module
        from tracker.store import PaperStore

        researchers = ResearcherStore(settings.researchers_path)
        researchers.upsert(make_researcher("jane"))  # no groups
        assert coverage_module.collect(PaperStore(settings.papers_path), researchers, group="round-one") == []

    def test_csv_has_one_row_per_paper(self, settings):
        from tracker import coverage as coverage_module
        from tracker.models import SourceName
        from tracker.store import PaperStore

        from conftest import make_paper

        researchers = ResearcherStore(settings.researchers_path)
        researchers.upsert(make_researcher("jane", openalex="A123"))
        papers = PaperStore(settings.papers_path)
        papers.upsert(make_paper("A Paper Worth Reporting", doi="10.1/a", tracked_for=["jane"]))

        entries = coverage_module.collect(papers, researchers)
        text = coverage_module.render_csv(entries, [SourceName.OPENALEX], [])
        lines = [line for line in text.splitlines() if line.strip()]
        assert len(lines) == 2
        assert "A Paper Worth Reporting" in lines[1]
