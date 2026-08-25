"""The CORE classification workflow: the taxonomy, the matcher, and the gate.

The model is stubbed throughout. These tests are about what the code does with an
answer — including an answer that points at the wrong row, arrives twice, or never
arrives at all — and about the property the whole workflow exists to have: a stored rank
can be re-derived from the table it claims to come from.
"""

from __future__ import annotations

import json

import pytest

from tracker.classify.gate import COMMITTABLE, apply_gate, verify_assignment
from tracker.classify.match import match_paper, supports
from tracker.classify.models import ClassificationMethod, ClassificationStatus, RankAssignment
from tracker.classify.pipeline import (
    ClassifyItem,
    ClassifyPayload,
    ClassifyServices,
    build_engine,
    new_payload,
    select_papers,
)
from tracker.classify.propose import MATCH_TOOL, VenueMatch, VenueMatcher, build_prompt
from tracker.classify.store import ClassificationStore
from tracker.classify.taxonomy import (
    CORE_TIERS,
    DEFAULT_TABLE_PATH,
    CoreRank,
    Taxonomy,
    TaxonomyError,
    local_table_path,
    normalize_acronym,
    resolve_table_path,
    write_table,
)
from tracker.models import VenueType, WorkType
from tracker.store import PaperStore
from tracker.workflow.engine import RunContext, StageFailure
from tracker.workflow.run_state import StageResult, WorkflowRun

from conftest import NOW, StubLLM, calls_tool, make_paper

# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------

TABLE = {
    "version": "test-table-1",
    "edition": "CORE2023",
    "entries": [
        {"acronym": "ICSE", "title": "International Conference on Software Engineering", "rank": "A*"},
        {
            "acronym": "FSE",
            "title": "ACM SIGSOFT Symposium on the Foundations of Software Engineering",
            "rank": "A*",
            "aliases": ["ESEC/FSE"],
        },
        {"acronym": "ICSA", "title": "IEEE International Conference on Software Architecture", "rank": "A"},
        {"acronym": "ECSA", "title": "European Conference on Software Architecture", "rank": "B"},
        {"acronym": "CC", "title": "International Conference on Compiler Construction", "rank": "A"},
        {"acronym": "CC", "title": "Conference on Cloud Computing", "rank": "C"},
        {"acronym": "MICCAI", "title": "International Conference on Medical Image Computing", "rank": "A"},
    ],
}


def write_table_json(tmp_path, document=None, name="table.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document or TABLE), encoding="utf-8")
    return path


@pytest.fixture
def taxonomy(tmp_path) -> Taxonomy:
    return Taxonomy.load(write_table_json(tmp_path))


def conference(title="A Structured Approach to Things", venue="ICSE", short="ICSE", **kwargs):
    """A conference paper as the sources hand it over."""
    paper = make_paper(
        title,
        venue=venue,
        venue_type=kwargs.pop("venue_type", VenueType.CONFERENCE),
        work_type=kwargs.pop("work_type", WorkType.CONFERENCE_PAPER),
        **kwargs,
    )
    if paper.venue is not None:
        paper.venue = paper.venue.model_copy(update={"short_name": short})
    return paper


def services_for(settings, taxonomy, *papers, matcher=None) -> ClassifyServices:
    papers_store = PaperStore(settings.papers_path)
    for paper in papers:
        papers_store.upsert(paper)
    papers_store.save()
    return ClassifyServices(
        settings=settings,
        papers=papers_store,
        classifications=ClassificationStore(settings.classifications_path),
        taxonomy=taxonomy,
        matcher=matcher,
    )


@pytest.fixture
def ctx(settings) -> RunContext:
    run = WorkflowRun(run_id="test-run", workflow="classify", started_at=NOW)
    return RunContext(settings=settings, run=run, stage=StageResult(name="resolve"), now=NOW)


def item_for(paper, taxonomy, *, candidates=None) -> ClassifyItem:
    result = match_paper(paper, taxonomy, now=NOW, run_id="test-run")
    item = ClassifyItem(
        paper_id=paper.paper_id,
        title=paper.title,
        year=paper.year,
        work_type=str(paper.work_type),
        venue_name=paper.venue.name if paper.venue else None,
        venue_short=paper.venue.short_name if paper.venue else None,
        venue_type=str(paper.venue.type) if paper.venue else None,
        candidates=candidates if candidates is not None else result.candidates,
    )
    return item


#: Resembles two table entries and quotes neither: 'CC' is ambiguous in the table and the
#: string is not the entry's title word for word, so nothing but the model can settle it.
#: (A string that *does* quote the title is settled by the substring tier — see
#: `test_a_quoted_table_title_settles_an_acronym_the_table_cannot`.)
CLOUD = "CC 2025: the Cloud Computing Conf."


def answers(*matches):
    return calls_tool(MATCH_TOOL["name"], {"matches": list(matches)})


def answer(index: int = 0, candidate: int = 0, confidence: float = 0.95, reasoning: str = "the acronym matches"):
    return {
        "paper_index": index,
        "candidate_index": candidate,
        "confidence": confidence,
        "reasoning": reasoning,
    }


# --------------------------------------------------------------------------------------
# The taxonomy
# --------------------------------------------------------------------------------------


def test_the_table_this_repository_ships_is_a_file_in_the_store():
    """Local data, not packaged data: it is editable and versioned where it is read."""
    assert DEFAULT_TABLE_PATH.name == "core_ranks.json"
    assert DEFAULT_TABLE_PATH.parent.name == "data"

    table = Taxonomy.load()
    assert table.path == DEFAULT_TABLE_PATH
    assert len(table) > 50
    entry = table.by_acronym("ICSE")[0]
    assert entry.rank is CoreRank.A_STAR
    assert entry.edition == "CORE2023"
    assert set(table.counts_by_rank()) <= CORE_TIERS


def test_every_rank_in_the_repository_table_is_one_a_table_may_state():
    for entry in Taxonomy.load().entries:
        assert entry.rank in CORE_TIERS


def test_a_store_with_its_own_table_uses_it(settings, tmp_path):
    assert resolve_table_path(settings) == DEFAULT_TABLE_PATH  # nothing local yet

    local = local_table_path(settings)
    write_table(Taxonomy.load(write_table_json(tmp_path)), local)
    assert resolve_table_path(settings) == local
    assert Taxonomy.load(resolve_table_path(settings)).by_acronym("ICSA")[0].rank is CoreRank.A


def test_an_explicitly_named_table_wins_over_the_store(settings, tmp_path):
    write_table(Taxonomy.load(write_table_json(tmp_path)), local_table_path(settings))
    settings.core_taxonomy_path = str(tmp_path / "elsewhere.json")
    assert resolve_table_path(settings) == tmp_path / "elsewhere.json"


def test_localizing_a_portal_csv_produces_an_editable_table(settings, tmp_path):
    export = tmp_path / "core.csv"
    export.write_text(
        "1,International Conference on Software Engineering,ICSE,CORE2023,A*,,4612,,,\n", encoding="utf-8"
    )
    write_table(Taxonomy.load(export), local_table_path(settings), note="localized")

    localized = Taxonomy.load(resolve_table_path(settings))
    assert localized.path == local_table_path(settings)
    assert localized.by_acronym("ICSE")[0].rank is CoreRank.A_STAR
    assert json.loads(local_table_path(settings).read_text())["note"] == "localized"


def test_a_localized_table_keeps_every_rank_and_alias(tmp_path, settings):
    original = Taxonomy.load(write_table_json(tmp_path))
    write_table(original, local_table_path(settings))
    copied = Taxonomy.load(local_table_path(settings))

    assert {(entry.key, entry.rank) for entry in copied.entries} == {
        (entry.key, entry.rank) for entry in original.entries
    }
    assert copied.by_acronym("ESEC/FSE")[0].acronym == "FSE"


def test_a_table_may_not_state_a_rank_that_describes_our_lookup(tmp_path):
    document = {"version": "bad", "edition": "CORE2023", "entries": [{"acronym": "X", "title": "X", "rank": "unknown"}]}
    with pytest.raises(TaxonomyError, match="describes our lookup"):
        Taxonomy.load(write_table_json(tmp_path, document, name="bad.json"))


def test_a_rank_outside_the_vocabulary_is_refused(tmp_path):
    document = {"version": "bad", "edition": "CORE2023", "entries": [{"acronym": "X", "title": "X", "rank": "A+"}]}
    with pytest.raises(TaxonomyError, match="not a CORE rank"):
        Taxonomy.load(write_table_json(tmp_path, document, name="bad.json"))


def test_colliding_acronyms_keep_both_entries(taxonomy):
    entries = taxonomy.by_acronym("CC")
    assert len(entries) == 2
    assert len({entry.key for entry in entries}) == 2


def test_core_portal_csv_is_read_with_or_without_a_header(tmp_path):
    headerless = tmp_path / "core.csv"
    headerless.write_text(
        "1,International Conference on Software Engineering,ICSE,CORE2023,A*,,4612,,,\n"
        "2,European Conference on Software Architecture,ECSA,CORE2023,B,,4612,,,\n",
        encoding="utf-8",
    )
    table = Taxonomy.load(headerless)
    assert table.by_acronym("ICSE")[0].rank is CoreRank.A_STAR
    assert table.by_acronym("ECSA")[0].rank is CoreRank.B

    with_header = tmp_path / "core-header.csv"
    with_header.write_text(
        "id,title,acronym,source,rank\n1,International Conference on Software Engineering,ICSE,CORE2023,a*\n",
        encoding="utf-8",
    )
    assert Taxonomy.load(with_header).by_acronym("icse")[0].rank is CoreRank.A_STAR


def test_the_national_and_regional_tiers_absorb_the_country_the_export_names(tmp_path):
    """The real CORE2023 export spells one tier a dozen ways. The country is CORE's
    sub-label on a tier this vocabulary already has, so it folds into that tier."""
    export = tmp_path / "core.csv"
    export.write_text(
        "1,A National Conference,NAT1,CORE2023,National: USA,,1,,,\n"
        "2,Another National Conference,NAT2,CORE2023,National:China,,1,,,\n"
        "3,A Third National Conference,NAT3,CORE2023,National Russia,,1,,,\n"
        "4,A Fourth National Conference,NAT4,CORE2023,National(Spain),,1,,,\n"
        "5,A Baltic Conference,REG1,CORE2023,Regional - Baltic,,1,,,\n"
        "6,A Nordic Conference,REG2,CORE2023,Regional:Scandinavia,,1,,,\n"
        "7,An Australasian Conference,AUSC,CORE2023,Australasian C,,1,,,\n"
        "8,A Niche Conference,NICHE,CORE2023,unranked: not primarily CS,,1,,,\n",
        encoding="utf-8",
    )
    table = Taxonomy.load(export)
    assert [entry.rank for entry in table.entries] == [
        CoreRank.NATIONAL,
        CoreRank.NATIONAL,
        CoreRank.NATIONAL,
        CoreRank.NATIONAL,
        CoreRank.REGIONAL,
        CoreRank.REGIONAL,
        CoreRank.AUSTRALASIAN_C,
        CoreRank.UNRANKED,
    ]


def test_a_row_that_states_a_status_rather_than_a_rank_is_dropped(tmp_path):
    """`TBR`, `Journal Published` and `Multiconference` say what happened to a venue, not
    what tier it holds. A paper there belongs in `unknown`, not in an invented `Unranked`."""
    export = tmp_path / "core.csv"
    export.write_text(
        "1,International Conference on Software Engineering,ICSE,CORE2023,A*,,1,,,\n"
        "2,A Conference Awaiting A Round,TBR1,CORE2023,TBR,,1,,,\n"
        "3,A Conference That Became A Journal,JP1,CORE2023,Journal Published,,1,,,\n"
        "4,An Umbrella Event,MC1,CORE2023,Multiconference,,1,,,\n",
        encoding="utf-8",
    )
    table = Taxonomy.load(export)
    assert [entry.acronym for entry in table.entries] == ["ICSE"]


def test_a_spelling_nobody_anticipated_is_still_an_error(tmp_path):
    """The reader folds what CORE actually writes and refuses the rest: a table that
    states something new is a file to look at, not a row to reinterpret."""
    export = tmp_path / "core.csv"
    export.write_text("1,A Conference,X,CORE2023,Platinum,,1,,,\n", encoding="utf-8")
    with pytest.raises(TaxonomyError):
        Taxonomy.load(export)


def test_the_digest_changes_when_the_table_does(tmp_path):
    first = Taxonomy.load(write_table_json(tmp_path))
    changed = {**TABLE, "entries": TABLE["entries"][:-1]}
    second = Taxonomy.load(write_table_json(tmp_path, changed, name="table2.json"))
    assert first.digest != second.digest


# --------------------------------------------------------------------------------------
# The deterministic matcher
# --------------------------------------------------------------------------------------


def test_a_journal_article_is_not_applicable_rather_than_unknown(taxonomy):
    result = match_paper(make_paper("A Journal Paper"), taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.NOT_APPLICABLE
    assert result.assignment.status is ClassificationStatus.NOT_APPLICABLE
    assert result.assignment.entry_key is None
    assert result.candidates == []


def test_an_acronym_in_the_table_needs_no_model(taxonomy):
    result = match_paper(conference(), taxonomy, now=NOW)
    assignment = result.assignment
    assert assignment.rank is CoreRank.A_STAR
    assert assignment.method is ClassificationMethod.EXACT_ACRONYM
    assert assignment.status is ClassificationStatus.RULE_OK
    assert assignment.entry_key == "CORE2023:ICSE"
    assert assignment.checked_by == "rules"
    assert assignment.taxonomy_version == taxonomy.version


def test_an_alias_matches_the_venue_it_belongs_to(taxonomy):
    result = match_paper(conference(venue="ESEC/FSE 2025", short="ESEC/FSE"), taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.A_STAR
    assert result.assignment.method is ClassificationMethod.ALIAS
    assert result.assignment.entry_acronym == "FSE"


def test_a_full_title_matches_when_no_acronym_was_recorded(taxonomy):
    paper = conference(venue="International Conference on Software Engineering", short=None)
    result = match_paper(paper, taxonomy, now=NOW)
    assert result.assignment.method is ClassificationMethod.EXACT_TITLE
    assert result.assignment.rank is CoreRank.A_STAR


def test_crossref_calling_proceedings_a_journal_article_does_not_lose_the_paper(taxonomy):
    """The work type says journal-article; the venue says conference. The venue wins."""
    paper = conference(work_type=WorkType.JOURNAL_ARTICLE)
    assert match_paper(paper, taxonomy, now=NOW).assignment.rank is CoreRank.A_STAR


def test_a_venue_the_table_does_not_list_is_unknown_not_a_guess(taxonomy):
    paper = conference(venue="Nordic Symposium on Kitchen Utensils", short="NSKU")
    result = match_paper(paper, taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.UNKNOWN
    assert result.assignment.status is ClassificationStatus.UNMATCHED
    assert result.assignment.method is ClassificationMethod.NO_MATCH


def test_a_record_with_no_venue_is_unknown(taxonomy):
    paper = conference(venue=None, short=None)
    result = match_paper(paper, taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.UNKNOWN
    assert "no venue" in result.assignment.reasoning


def test_an_acronym_two_venues_share_is_not_decided_by_rules(taxonomy):
    """CC is compiler construction in one community and cloud computing in another."""
    result = match_paper(conference(venue="CC", short="CC"), taxonomy, now=NOW)
    assert result.assignment is None
    assert {entry.rank for entry in result.candidates} == {CoreRank.A, CoreRank.C}


def test_a_near_title_becomes_a_candidate_rather_than_a_match(taxonomy):
    paper = conference(venue="International Conference on Software Architecture", short=None)
    result = match_paper(paper, taxonomy, now=NOW)
    assert result.assignment is None
    assert "ICSA" in {entry.acronym for entry in result.candidates}


def test_support_rejects_an_entry_the_venue_string_never_mentions(taxonomy):
    icse = taxonomy.by_acronym("ICSE")[0]
    assert supports(icse, venue_name="46th International Conference on Software Engineering", venue_short="ICSE")
    assert not supports(icse, venue_name="Conference on Cloud Computing", venue_short="CC")


def test_normalize_acronym_ignores_punctuation_and_case():
    assert normalize_acronym("ESEC/FSE") == normalize_acronym("esec fse")


# --------------------------------------------------------------------------------------
# The model step
# --------------------------------------------------------------------------------------


def test_the_model_has_no_way_to_state_a_rank():
    """The rank is read off the table entry, so the answer schema has no field for one."""
    assert "rank" not in json.dumps(MATCH_TOOL["input_schema"]["properties"]["matches"])
    with pytest.raises(Exception):
        VenueMatch(paper_index=0, candidate_index=0, confidence=1.0, reasoning="x", rank="A*")


def test_the_prompt_shows_candidates_without_their_ranks(taxonomy):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    prompt = build_prompt([item])
    assert "Compiler Construction" in prompt
    assert '"A"' not in prompt and "rank" not in prompt


def test_a_chosen_candidate_takes_its_rank_from_the_table(settings, taxonomy, ctx):
    item = item_for(conference(venue=CLOUD, short="CC"), taxonomy)
    chosen = next(index for index, entry in enumerate(item.candidates) if entry.rank is CoreRank.C)
    matcher = VenueMatcher(settings, StubLLM(answers(answer(candidate=chosen))))

    matcher.resolve([item], ctx, taxonomy)

    assert item.assignment.rank is CoreRank.C
    assert item.assignment.status is ClassificationStatus.LLM_OK
    assert item.assignment.method is ClassificationMethod.LLM_MATCHED
    assert item.assignment.entry_key == item.candidates[chosen].key
    assert item.assignment.checked_by == "stub/stub-model"


def test_none_of_the_candidates_is_a_stated_unknown(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    VenueMatcher(settings, StubLLM(answers(answer(candidate=-1)))).resolve([item], ctx, taxonomy)
    assert item.assignment.rank is CoreRank.UNKNOWN
    assert item.assignment.status is ClassificationStatus.UNMATCHED


def test_an_index_outside_the_candidate_list_is_held(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    VenueMatcher(settings, StubLLM(answers(answer(candidate=99)))).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.QUARANTINED
    assert "outside" in item.assignment.reasoning


def test_a_choice_the_venue_string_does_not_support_is_held(settings, taxonomy, ctx):
    """What an off-by-one in a batch looks like: a real index, an unrelated venue."""
    item = item_for(
        conference(venue=CLOUD, short="CC"),
        taxonomy,
        candidates=[taxonomy.by_acronym("MICCAI")[0]],
    )
    VenueMatcher(settings, StubLLM(answers(answer(candidate=0)))).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.QUARANTINED
    assert "does not support" in item.assignment.reasoning


def test_confidence_below_the_floor_is_held(settings, taxonomy, ctx):
    item = item_for(conference(venue=CLOUD, short="CC"), taxonomy)
    chosen = next(index for index, entry in enumerate(item.candidates) if entry.rank is CoreRank.C)
    VenueMatcher(settings, StubLLM(answers(answer(candidate=chosen, confidence=0.3)))).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.QUARANTINED
    assert "below floor" in item.assignment.reasoning


def test_a_paper_the_model_never_answered_is_held(settings, taxonomy, ctx):
    first = item_for(conference(venue="CC", short="CC"), taxonomy)
    second = item_for(conference("Another Paper", venue="CC", short="CC"), taxonomy)
    VenueMatcher(settings, StubLLM(answers(answer(index=0)))).resolve([first, second], ctx, taxonomy)
    assert second.assignment.status is ClassificationStatus.QUARANTINED
    assert "no answer" in second.assignment.reasoning


def test_two_answers_for_one_paper_leave_the_second_ignored(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    stub = StubLLM(answers(answer(candidate=-1), answer(candidate=0)))
    VenueMatcher(settings, stub).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.UNMATCHED
    assert any("two answers" in error for error in ctx.stage.errors)


def test_an_answer_outside_the_batch_is_reported_and_the_paper_held(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    VenueMatcher(settings, StubLLM(answers(answer(index=7)))).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.QUARANTINED
    assert any("outside the batch" in error for error in ctx.stage.errors)


def test_without_a_model_key_nothing_is_classified_by_guesswork(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    VenueMatcher(settings).resolve([item], ctx, taxonomy)
    assert item.assignment.status is ClassificationStatus.QUARANTINED
    assert item.assignment.rank is CoreRank.UNKNOWN


def test_a_malformed_response_is_retried_once_then_held(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    stub = StubLLM(calls_tool("something_else", {}), calls_tool("something_else", {}))
    VenueMatcher(settings, stub).resolve([item], ctx, taxonomy)
    assert len(stub.calls) == 2
    assert item.assignment.status is ClassificationStatus.QUARANTINED


# --------------------------------------------------------------------------------------
# The two signals outside the venue string
# --------------------------------------------------------------------------------------

SATELLITE_TABLE = {
    "version": "satellite-table-1",
    "edition": "CORE2023",
    "entries": [
        {"acronym": "ICSE", "title": "International Conference on Software Engineering", "rank": "A*"},
        {"acronym": "SEAMS", "title": "International Symposium on Software Engineering for Adaptive and Self-Managing Systems", "rank": "A"},
        {"acronym": "MOBICOM", "title": "International Conference on Mobile Computing and Networking", "rank": "A*"},
        {"acronym": "DCC", "title": "Data Compression Conference", "rank": "B"},
        {"acronym": "WETICE", "title": "IEEE International Workshop on Enabling Technologies", "rank": "C"},
    ],
}


@pytest.fixture
def satellite_taxonomy(tmp_path) -> Taxonomy:
    return Taxonomy.load(write_table_json(tmp_path, SATELLITE_TABLE, name="satellite.json"))


def dblp(paper, key):
    paper.ids.dblp_key = key
    return paper


def test_the_dblp_key_names_the_venue_the_string_cannot(satellite_taxonomy):
    """The venue string here is unreadable by any rule — a catalogue number and an
    apostrophe-year. The key that DBLP curates per venue is not."""
    paper = dblp(
        conference(venue="Proceedings DCC'99 Data Compression Conference (Cat. No. PR00096)", short=None),
        "conf/dcc/WagnerHHHS99",
    )
    result = match_paper(paper, satellite_taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.B
    assert result.assignment.method is ClassificationMethod.DBLP_KEY
    assert result.assignment.entry_key == "CORE2023:DCC"
    assert result.assignment.matched_on == "conf/dcc/WagnerHHHS99"


def test_a_workshop_filed_under_its_host_conference_is_refused(satellite_taxonomy):
    """DBLP files co-located events under the host's key: a decade of VANET workshops sit
    under `conf/mobicom/`. Trusting the key alone would report a workshop as A*."""
    paper = dblp(
        conference(venue="Proceedings of the 2nd ACM international workshop on Vehicular ad hoc networks", short=None),
        "conf/mobicom/Torrent-MorenoJH04",
    )
    result = match_paper(paper, satellite_taxonomy, now=NOW)
    # Whatever else happens to it, it is not MobiCom's A*: with this table there is not
    # even a fuzzy candidate left, so it comes back as the stated gap instead.
    assert result.assignment.rank is CoreRank.UNKNOWN
    assert result.assignment.entry_key is None


def test_a_workshop_the_table_itself_ranks_is_not_refused(satellite_taxonomy):
    """The guard compares the venue string against the entry's own words. CORE ranks
    workshops too, and WETICE is one in the table's own title."""
    paper = dblp(
        conference(venue="Proceedings Tenth IEEE International Workshop on Enabling Technologies", short=None),
        "conf/wetice/HartensteinJLSSW01",
    )
    result = match_paper(paper, satellite_taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.C
    assert result.assignment.entry_key == "CORE2023:WETICE"


def test_a_quoted_table_title_beats_the_shorter_entry_it_contains(satellite_taxonomy):
    """SEAMS's title opens with ICSE's. Taking the first hit would file an A conference
    as an A*, so the longest quoted title wins."""
    paper = conference(
        venue="Proceedings of the 15th International Symposium on Software Engineering for Adaptive and Self-Managing Systems",
        short=None,
    )
    result = match_paper(paper, satellite_taxonomy, now=NOW)
    assert result.assignment.method is ClassificationMethod.TITLE_SUBSTRING
    assert result.assignment.entry_key == "CORE2023:SEAMS"


def test_two_signals_that_disagree_settle_nothing(satellite_taxonomy):
    """A SEAMS paper filed under `conf/icse/`: the key says A*, the venue string says A.
    Neither is reliably right, so the paper is held rather than decided."""
    paper = dblp(
        conference(
            venue="Proceedings of the 15th International Symposium on Software Engineering for Adaptive and Self-Managing Systems",
            short=None,
        ),
        "conf/icse/ScheererKRB20",
    )
    result = match_paper(paper, satellite_taxonomy, now=NOW)
    assert result.assignment is None
    assert result.candidates


def test_a_quoted_table_title_settles_an_acronym_the_table_cannot(taxonomy):
    """`CC` is two conferences at different ranks, so the acronym rule stays silent. The
    venue string quoting one entry's title settles which of them it is."""
    result = match_paper(conference(venue="CC 2025: the Conference on Cloud Computing", short="CC"), taxonomy, now=NOW)
    assert result.assignment.rank is CoreRank.C
    assert result.assignment.method is ClassificationMethod.TITLE_SUBSTRING


def test_a_journals_key_is_not_read_as_a_venue(satellite_taxonomy):
    """`journals/` names a journal, which CORE does not rank; only `conf/` is a venue."""
    from tracker.classify.match import dblp_venue_acronym

    assert dblp_venue_acronym("conf/icse/GrassiMM13") == "icse"
    assert dblp_venue_acronym("journals/tse/Meyer92") is None
    assert dblp_venue_acronym(None) is None


# --------------------------------------------------------------------------------------
# The gate
# --------------------------------------------------------------------------------------


def payload_with(*items, taxonomy) -> ClassifyPayload:
    payload = ClassifyPayload(
        paper_ids=[item.paper_id for item in items],
        taxonomy_version=taxonomy.version,
        taxonomy_digest=taxonomy.digest,
    )
    payload.items = list(items)
    return payload


def test_the_gate_commits_only_statuses_it_trusts():
    assert ClassificationStatus.PENDING not in COMMITTABLE
    assert ClassificationStatus.QUARANTINED not in COMMITTABLE


def test_an_unclassified_item_is_refused_rather_than_committed(settings, taxonomy, ctx):
    item = item_for(conference(venue="CC", short="CC"), taxonomy)
    payload = payload_with(item, taxonomy=taxonomy)
    apply_gate(payload, ctx, services_for(settings, taxonomy))
    assert payload.accepted == []
    assert "no stage produced a classification" in payload.refused[0].reason


def test_a_rank_the_table_does_not_state_is_refused(settings, taxonomy, ctx):
    """The gate re-derives; a rank that drifted from its entry cannot be committed."""
    paper = conference()
    item = item_for(paper, taxonomy)
    item.assignment = match_paper(paper, taxonomy, now=NOW).assignment.model_copy(update={"rank": CoreRank.C})
    payload = payload_with(item, taxonomy=taxonomy)

    apply_gate(payload, ctx, services_for(settings, taxonomy))

    assert payload.accepted == []
    assert "re-derivation" in payload.refused[0].reason


def test_an_assignment_from_another_table_is_refused(settings, taxonomy, tmp_path, ctx):
    paper = conference()
    item = item_for(paper, taxonomy)
    item.assignment = match_paper(paper, taxonomy, now=NOW).assignment.model_copy(
        update={"taxonomy_digest": "not-this-table"}
    )
    payload = payload_with(item, taxonomy=taxonomy)

    apply_gate(payload, ctx, services_for(settings, taxonomy))

    assert "the run holds" in payload.refused[0].reason


def test_verify_assignment_holds_for_a_clean_rule_match(taxonomy):
    assignment = match_paper(conference(), taxonomy, now=NOW).assignment
    assert verify_assignment(assignment, taxonomy) is None
    assert verify_assignment(assignment, taxonomy, require_digest=True) is None


def test_verify_assignment_reports_an_entry_the_table_lost(taxonomy, tmp_path):
    assignment = match_paper(conference(), taxonomy, now=NOW).assignment
    smaller = Taxonomy.load(
        write_table_json(tmp_path, {**TABLE, "entries": TABLE["entries"][1:]}, name="smaller.json")
    )
    assert "holds no entry" in verify_assignment(assignment, smaller)


def test_a_not_applicable_assignment_may_not_name_an_entry(taxonomy):
    assignment = match_paper(make_paper("A Journal Paper"), taxonomy, now=NOW).assignment
    tampered = assignment.model_copy(update={"entry_key": "CORE2023:ICSE"})
    assert "must not name a table entry" in verify_assignment(tampered, taxonomy)


# --------------------------------------------------------------------------------------
# The workflow, end to end
# --------------------------------------------------------------------------------------


class StubMatcher:
    """Answers by index, like the real one, without a provider behind it."""

    def __init__(self, choice: int = 0, confidence: float = 0.9) -> None:
        self.choice = choice
        self.confidence = confidence
        self.seen: list[str] = []

    def resolve(self, items, ctx, taxonomy) -> None:
        from tracker.classify.propose import VenueMatcher

        stub = StubLLM(
            answers(
                *[
                    answer(index=index, candidate=self.choice, confidence=self.confidence)
                    for index in range(len(items))
                ]
            )
        )
        self.seen.extend(item.paper_id for item in items)
        VenueMatcher(ctx.settings, stub).resolve(items, ctx, taxonomy)


def run_workflow(services, papers, **kwargs):
    payload = new_payload(papers=papers, taxonomy=services.taxonomy, refresh=kwargs.pop("refresh", False))
    engine = build_engine(services)
    return engine.start(payload, **kwargs)


def test_a_run_classifies_writes_and_holds_what_it_could_not_decide(settings, taxonomy):
    clean = conference("Rules Settle This One")
    journal = make_paper("A Journal Paper")
    undecided = conference("The Model Must Choose", venue="CC", short="CC")
    services = services_for(settings, taxonomy, clean, journal, undecided, matcher=StubMatcher(choice=99))

    run, payload = run_workflow(services, services.papers.all())

    assert run.summary["classified"] == 2  # the rule match and the journal article
    assert run.summary["held"] == 1
    stored = ClassificationStore.load(settings.classifications_path)
    assert stored.get(clean.paper_id).rank is CoreRank.A_STAR
    assert stored.get(journal.paper_id).rank is CoreRank.NOT_APPLICABLE
    assert stored.get(undecided.paper_id) is None
    held = settings.classify_quarantine_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(held) == 1 and undecided.paper_id in held[0]


def test_the_model_path_commits_the_rank_the_table_states(settings, taxonomy):
    paper = conference("Cloudy", venue=CLOUD, short="CC")
    services = services_for(settings, taxonomy, paper, matcher=StubMatcher(choice=0))

    run, payload = run_workflow(services, [paper])

    stored = ClassificationStore.load(settings.classifications_path).get(paper.paper_id)
    assert stored.status is ClassificationStatus.LLM_OK
    assert stored.rank is taxonomy.get(stored.entry_key).rank


def test_a_dry_run_writes_nothing(settings, taxonomy):
    paper = conference()
    services = services_for(settings, taxonomy, paper)

    run, _ = run_workflow(services, [paper], dry_run=True)

    assert run.summary["classified"] == 1
    assert not settings.classifications_path.exists()


def test_a_second_run_leaves_papers_already_classified_alone(settings, taxonomy):
    paper = conference()
    services = services_for(settings, taxonomy, paper)
    run_workflow(services, [paper])

    again = services_for(settings, taxonomy, paper)
    again.classifications = ClassificationStore.load(settings.classifications_path)
    run, payload = run_workflow(again, [paper])

    assert payload.skipped == [paper.paper_id]
    assert run.summary["classified"] == 0

    refreshed, payload = run_workflow(again, [paper], refresh=True)
    assert payload.skipped == []
    assert refreshed.summary["classified"] == 1


def test_a_new_table_makes_an_old_classification_stale(settings, taxonomy, tmp_path):
    paper = conference("Architecture Work", venue="IEEE International Conference on Software Architecture", short="ICSA")
    services = services_for(settings, taxonomy, paper)
    run_workflow(services, [paper])

    promoted = {**TABLE, "version": "test-table-2"}
    promoted["entries"] = [
        {**entry, "rank": "A*"} if entry["acronym"] == "ICSA" else entry for entry in TABLE["entries"]
    ]
    newer = Taxonomy.load(write_table_json(tmp_path, promoted, name="promoted.json"))

    from tracker.classify import report as rank_report

    services.taxonomy = newer
    services.classifications = ClassificationStore.load(settings.classifications_path)
    problems = rank_report.recheck(services)
    assert len(problems) == 1
    assert "the assignment says A" in problems[0][1]


def test_an_interrupted_run_resumes_from_its_snapshot(settings, taxonomy):
    paper = conference("The Model Must Choose", venue="CC", short="CC")

    class Broken:
        def resolve(self, items, ctx, taxonomy):
            raise RuntimeError("provider exploded")

    services = services_for(settings, taxonomy, paper, matcher=Broken())
    with pytest.raises(StageFailure) as failure:
        run_workflow(services, [paper])
    run_id = failure.value.run_id

    services.matcher = StubMatcher(choice=0)
    run, payload = build_engine(services).resume(run_id, ClassifyPayload)

    assert [item.paper_id for item in payload.items] == [paper.paper_id]
    assert run.summary["classified"] == 1


def test_select_papers_is_stable_and_filters(settings, taxonomy):
    early = conference("Early", year=2019)
    late = conference("Late", year=2025)
    journal = make_paper("A Journal Paper", year=2025)
    services = services_for(settings, taxonomy, early, late, journal)

    assert [paper.title for paper in select_papers(services, since_year=2020)] == ["A Journal Paper", "Late"]
    assert [paper.title for paper in select_papers(services, conference_only=True)] == ["Early", "Late"]
    assert select_papers(services) == select_papers(services)


# --------------------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------------------


def test_the_distribution_separates_unclassified_from_unknown(settings, taxonomy):
    from tracker.classify import report as rank_report

    ranked = conference("Ranked")
    never = conference("Never Classified", venue="Nordic Symposium on Kitchen Utensils", short="NSKU")
    services = services_for(settings, taxonomy, ranked, never)
    run_workflow(services, [ranked])
    services.classifications = ClassificationStore.load(settings.classifications_path)

    rows = rank_report.rows_for(services, services.papers.all())
    counts = rank_report.distribution(rows)
    assert counts == {"A*": 1, rank_report.UNCLASSIFIED: 1}
    assert "A*" in rank_report.render_csv(rows)
    assert "unclassified" in rank_report.explain(services, never.paper_id)
    assert "holds against" in rank_report.explain(services, ranked.paper_id)
