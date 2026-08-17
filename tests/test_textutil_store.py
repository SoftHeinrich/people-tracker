"""Normalization keys and the storage layer."""

from __future__ import annotations

import json

import pytest

from tracker.models import SourceName
from tracker.store import PaperStore, ResearcherStore, StateStore, StoreError, atomic_write_text
from tracker.textutil import normalize_arxiv_id, normalize_doi, normalize_orcid, normalize_title, slugify, surname

from conftest import make_paper, make_researcher


class TestNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("https://doi.org/10.1145/ABC.123", "10.1145/abc.123"),
            ("doi:10.1000/XYZ", "10.1000/xyz"),
            ("  10.1000/xyz.  ", "10.1000/xyz"),
            (None, None),
        ],
    )
    def test_doi(self, raw, expected):
        assert normalize_doi(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("arxiv.org/abs/2401.01234v3", "2401.01234"),
            ("arXiv:2401.01234", "2401.01234"),
            ("hep-th/9901001v2", "hep-th/9901001"),
            ("not an id", None),
        ],
    )
    def test_arxiv(self, raw, expected):
        assert normalize_arxiv_id(raw) == expected

    def test_orcid(self):
        assert normalize_orcid("https://orcid.org/0000-0002-1825-0097") == "0000-0002-1825-0097"
        assert normalize_orcid("0000000218250097") == "0000-0002-1825-0097"
        assert normalize_orcid("123") is None

    def test_title_folds_latex_diacritics_and_punctuation(self):
        assert normalize_title(r"On $\alpha$-Convergence of Müller Nets!") == "on convergence of muller nets"
        # The unicode and LaTeX spellings of the same title collapse to the same key.
        assert normalize_title("On α-Convergence of Muller Nets") == normalize_title(r"On $\alpha$-Convergence of Müller Nets")

    def test_surname_handles_particles_and_inversion(self):
        assert surname("Jane van der Berg") == "van der berg"
        assert surname("Zhang, Wei") == "zhang"
        assert surname("Yoshua Bengio") == "bengio"

    def test_slugify(self):
        assert slugify("Jane Müller-Berg, KIT") == "jane-muller-berg-kit"


class TestPaperStore:
    def test_roundtrip_and_indexes(self, settings):
        store = PaperStore(settings.papers_path)
        paper = make_paper("Indexed Paper", doi="10.1/abc", arxiv_id="2401.00001")
        store.upsert(paper)
        store.save()

        reloaded = PaperStore.load(settings.papers_path)
        assert len(reloaded) == 1
        assert reloaded.by_doi("10.1/abc").paper_id == paper.paper_id
        assert reloaded.by_arxiv("2401.00001").paper_id == paper.paper_id
        assert reloaded.by_title_norm(paper.title_norm)[0].paper_id == paper.paper_id

    def test_removing_clears_indexes(self, settings):
        store = PaperStore(settings.papers_path)
        paper = make_paper("Doomed", doi="10.1/doomed")
        store.upsert(paper)
        store.remove(paper.paper_id)
        assert store.by_doi("10.1/doomed") is None
        assert store.by_title_norm(paper.title_norm) == []

    def test_corrupt_line_reports_its_location(self, settings):
        settings.papers_path.write_text('{"paper_id": "x"}\nnot json\n', encoding="utf-8")
        with pytest.raises(StoreError) as excinfo:
            PaperStore.load(settings.papers_path)
        assert "papers.jsonl:1" in str(excinfo.value)

    def test_corpus_signature_separates_self_from_coauthors(self, settings):
        store = PaperStore(settings.papers_path)
        paper = make_paper("Shared", authors=["Jane Zhang", "Ada Lovelace"], tracked_for=["jane"])
        paper.authors[0].tracked_researcher_id = "jane"
        paper.authors[0].raw_affiliations = ["Karlsruhe Institute of Technology"]
        store.upsert(paper)
        coauthors, affiliations = store.corpus_signature("jane")
        assert coauthors == {"lovelace"}
        assert any("karlsruhe" in affiliation for affiliation in affiliations)


class TestAtomicWrite:
    def test_previous_file_survives_a_failed_write(self, settings, monkeypatch):
        target = settings.data_dir / "thing.json"
        atomic_write_text(target, "original")

        import tracker.store as store_module

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(store_module.os, "replace", boom)
        with pytest.raises(OSError):
            atomic_write_text(target, "replacement")

        assert target.read_text() == "original"
        leftovers = list(settings.data_dir.glob(".thing.json.*"))
        assert leftovers == [], "temporary file was not cleaned up"


class TestResearcherAndState:
    def test_researcher_roundtrip(self, settings):
        store = ResearcherStore(settings.researchers_path)
        store.upsert(make_researcher())
        store.save()
        reloaded = ResearcherStore.load(settings.researchers_path)
        assert reloaded.get("jane-zhang-kit").display_name == "Jane Zhang"
        assert json.loads(settings.researchers_path.read_text())["version"] == 1

    def test_rejects_a_newer_schema(self, settings):
        settings.researchers_path.write_text('{"version": 99, "researchers": []}', encoding="utf-8")
        with pytest.raises(StoreError, match="newer version"):
            ResearcherStore.load(settings.researchers_path)

    def test_state_cursors(self, settings):
        state = StateStore(settings.state_path)
        from datetime import date

        state.set_watermark("jane", SourceName.OPENALEX, date(2025, 5, 1))
        state.record_source_outcome("jane", SourceName.ARXIV, run_id="r1", fetched=0, error="boom")
        state.save()

        reloaded = StateStore.load(settings.state_path)
        assert reloaded.watermark("jane", SourceName.OPENALEX) == date(2025, 5, 1)
        assert reloaded.last_error("jane", SourceName.ARXIV) == "boom"
        assert reloaded.watermark("jane", SourceName.DBLP) is None


# --------------------------------------------------------------------------------------
# Source identifiers that live data proved fragile
# --------------------------------------------------------------------------------------


class TestDblpIdentifiers:
    """Both of these silently cost us ids on the first real import."""

    def test_a_letter_bucket_pid_is_parsed_whole(self):
        from tracker.sources.dblp import DblpAdapter

        adapter = DblpAdapter(http=None)
        # 'r/RalfReussner' truncated to 'RalfReussner' is a different, nonexistent person.
        assert adapter.parse_url("https://dblp.org/pid/r/RalfReussner") == "r/RalfReussner"
        assert adapter.parse_url("https://dblp.org/pid/51/1757") == "51/1757"
        assert adapter.parse_url("https://dblp.org/pid/178/3095-1") == "178/3095-1"

    def test_a_homonym_marker_is_not_part_of_the_name(self):
        from tracker.textutil import strip_homonym_marker

        # DBLP's marker means nothing at ORCID, Semantic Scholar or arXiv, where it
        # simply matches no one.
        assert strip_homonym_marker("Peter Sanders 0001") == "Peter Sanders"
        assert strip_homonym_marker("Dominik Schreiber 0001") == "Dominik Schreiber"
        # A year that is part of the actual title of a work must survive.
        assert strip_homonym_marker("Jane Zhang") == "Jane Zhang"

    def test_inline_markup_does_not_truncate_a_title(self):
        from xml.etree import ElementTree

        from tracker.sources.dblp import _entry_to_dict

        # DBLP writes maths as child elements. Reading `.text` stopped at '<sub>' and
        # stored the title as 'Computing L', which made the arXiv and the SoCG record of
        # one paper carry two different dedupe keys — the paper appeared twice.
        entry = ElementTree.fromstring(
            "<inproceedings key='conf/compgeom/AngrickBGK26'>"
            "<title>Computing L<sub>&#8734;</sub> Hausdorff Distances Under Translations.</title>"
            "<year>2026</year></inproceedings>"
        )
        assert _entry_to_dict(entry)["title"] == "Computing L∞ Hausdorff Distances Under Translations."


class TestProfileLinks:
    def test_only_ids_the_record_holds_produce_a_link(self):
        from tracker.links import missing_ids, profile_links

        from conftest import make_researcher

        person = make_researcher("jane", orcid="0000-0002-1825-0097", openalex="A123")
        person.ids.dblp = "r/RalfReussner"
        person.ids.kitopen = "p3037.105"
        links = profile_links(person)

        assert links["orcid"] == "https://orcid.org/0000-0002-1825-0097"
        assert links["openalex"] == "https://openalex.org/A123"
        assert links["dblp"] == "https://dblp.org/pid/r/RalfReussner"
        assert "p3037.105" in links["kitopen"] and "1000.105" in links["kitopen"]
        assert "semantic_scholar" not in links, "no id, no invented URL"
        assert "semantic_scholar" in missing_ids(person)
