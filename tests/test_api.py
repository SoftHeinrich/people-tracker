"""The public read-only surface.

Everything here runs the ASGI app in-process through `TestClient`; no socket is opened
and no source or model is reached, so the suite's rule holds. The tests that matter most
are not the happy paths: they are the ones asserting what the API *refuses* to publish
and refuses to do.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from tracker.models import (
    Correction,
    Flag,
    FlagCode,
    FlagSeverity,
    Resolution,
    ResolutionMethod,
    SourceName,
    Verification,
    VerificationStatus,
)
from tracker.store import PaperStore, ResearcherStore

from conftest import NOW, make_paper, make_researcher

fastapi = pytest.importorskip("fastapi", reason="the web extra is not installed")
from fastapi.testclient import TestClient  # noqa: E402

from tracker.api import create_app  # noqa: E402


@pytest.fixture
def store(settings):
    """A watchlist of two, one paper each, plus a shared one — written to disk."""
    researchers = ResearcherStore.load(settings.researchers_path)
    jane = make_researcher("jane-zhang-kit", display_name="Jane Zhang", openalex="A123")
    jane.groups = ["robotics-lab"]
    jane.resolution = Resolution(
        method=ResolutionMethod.LLM_RANKED,
        confidence=0.95,
        evidence=["shares 12 DOIs with the DBLP pid"],
        alternatives_rejected=["A999 (1 work, no overlap)"],
        resolved_at=NOW,
    )
    ada = make_researcher("ada-lovelace-kit", display_name="Ada Lovelace", openalex="A456")
    ada.groups = ["robotics-lab", "ess"]
    researchers.upsert(jane)
    researchers.upsert(ada)
    researchers.save()

    papers = PaperStore.load(settings.papers_path)
    solo = make_paper(
        "A Structured Approach to Things",
        year=2025,
        doi="10.1/one",
        authors=["Jane Zhang", "Karl Mentor"],
        tracked_for=["jane-zhang-kit"],
    )
    shared = make_paper(
        "Two People Wrote This",
        year=2024,
        doi="10.1/two",
        authors=["Jane Zhang", "Ada Lovelace"],
        tracked_for=["jane-zhang-kit", "ada-lovelace-kit"],
    )
    older = make_paper(
        "An Older Result",
        year=2019,
        doi="10.1/three",
        authors=["Ada Lovelace", "Karl Mentor"],
        tracked_for=["ada-lovelace-kit"],
    )
    older.collections = ["kitopen:kikit"]
    for paper in (solo, shared, older):
        papers.upsert(paper)
    papers.save()
    return settings


@pytest.fixture
def client(store):
    return TestClient(create_app(store))


# --------------------------------------------------------------------------------------
# What it refuses to publish, and refuses to do
# --------------------------------------------------------------------------------------


def test_no_verification_or_flags_reach_the_wire(settings, client):
    """The projection exists for this. A model's verdict about a named person's paper is
    for the maintainer's CLI, not for the internet."""
    papers = PaperStore.load(settings.papers_path)
    paper = papers.all()[0]
    paper.verification = Verification(
        status=VerificationStatus.LLM_CORRECTED,
        checked_by="openai/gpt-5.6-terra",
        confidence=0.82,
        reasoning="the venue is a conference, not a journal",
        corrections=[Correction(field="work_type", old="journal-article", new="conference-paper")],
    )
    paper.flags = [Flag(code=FlagCode.WEAK_ATTRIBUTION, severity=FlagSeverity.WARN, detail="arxiv name query")]
    papers.upsert(paper)
    papers.save()

    for path in (
        "/api/v1/papers",
        f"/api/v1/papers/{paper.paper_id}",
        "/api/v1/researchers/jane-zhang-kit/brief",
    ):
        body = client.get(path).text
        assert "verification" not in body
        assert "gpt-5.6-terra" not in body
        assert "weak_attribution" not in body
        assert "title_norm" not in body
        assert "raw_hash" not in body


def test_every_write_verb_is_refused(client):
    """There is no write path at all: a correction is a mail to the maintainer."""
    for method, path in (
        ("post", "/api/v1/researchers"),
        ("put", "/api/v1/researchers/jane-zhang-kit"),
        ("delete", "/api/v1/papers/doi:10.1/one"),
        ("post", "/api/v1/papers"),
    ):
        response = client.request(method.upper(), path)
        assert response.status_code in {404, 405}, (method, path, response.status_code)


def test_the_store_is_untouched_by_a_read(settings, client):
    before = settings.papers_path.read_bytes(), settings.researchers_path.read_bytes()
    client.get("/api/v1/papers")
    client.get("/api/v1/researchers/jane-zhang-kit/brief")
    client.get("/api/v1/coverage")
    assert (settings.papers_path.read_bytes(), settings.researchers_path.read_bytes()) == before


def test_indexing_is_refused_at_the_header_and_in_robots(client):
    assert client.get("/api/v1/meta").headers["x-robots-tag"] == "noindex, nofollow"
    assert "Disallow: /" in client.get("/robots.txt").text


# --------------------------------------------------------------------------------------
# Researchers
# --------------------------------------------------------------------------------------


def test_researcher_list_and_group_filter(client):
    everyone = client.get("/api/v1/researchers").json()
    assert [person["researcher_id"] for person in everyone] == ["ada-lovelace-kit", "jane-zhang-kit"]

    ess = client.get("/api/v1/researchers", params={"group": "ess"}).json()
    assert [person["researcher_id"] for person in ess] == ["ada-lovelace-kit"]


def test_researcher_detail_carries_the_identity_evidence(client):
    person = client.get("/api/v1/researchers/jane-zhang-kit").json()
    assert person["evidence"]["method"] == "llm_ranked"
    assert person["evidence"]["evidence"] == ["shares 12 DOIs with the DBLP pid"]
    # The gaps are part of the record: an id the evidence could not confirm is empty on
    # purpose, and saying so is the difference between coverage and apparent coverage.
    assert "orcid" in person["missing_ids"]
    assert person["ids"] == {"openalex": "A123"}


def test_unknown_researcher_is_a_404_not_an_empty_answer(client):
    response = client.get("/api/v1/researchers/jane-zhang-tud")
    assert response.status_code == 404
    assert "jane-zhang-tud" in response.json()["detail"]


# --------------------------------------------------------------------------------------
# Brief
# --------------------------------------------------------------------------------------


def test_brief_windows_on_publication_date_and_reports_staleness(client):
    brief = client.get("/api/v1/researchers/jane-zhang-kit/brief", params={"year": 2025}).json()
    assert brief["total"] == 1
    assert brief["corpus_size"] == 2
    assert brief["papers"][0]["year"] == 2025
    # An empty window and a never-pulled record look identical without this.
    assert "jane-zhang-kit" in brief["last_pull"]
    assert brief["breakdowns"]["by_work_type"] == {"journal-article": 1}


def test_brief_counts_a_shared_paper_once_for_a_group(client):
    brief = client.get("/api/v1/groups/robotics-lab/brief").json()
    assert brief["scope"] == "group:robotics-lab"
    assert brief["total"] == 3  # 2 + 2 researchers' papers, one of them shared


def test_brief_paginates(client):
    page = client.get("/api/v1/groups/robotics-lab/brief", params={"limit": 1, "offset": 1}).json()
    assert page["total"] == 3
    assert len(page["papers"]) == 1


def test_brief_for_an_empty_group_is_a_404(client):
    assert client.get("/api/v1/groups/nobody/brief").status_code == 404


# --------------------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------------------


def test_search_matches_across_title_author_and_venue(client):
    assert client.get("/api/v1/papers", params={"q": "structured"}).json()["total"] == 1
    assert client.get("/api/v1/papers", params={"q": "lovelace"}).json()["total"] == 2
    assert client.get("/api/v1/papers", params={"q": "journal of testing"}).json()["total"] == 3
    assert client.get("/api/v1/papers", params={"q": "structured lovelace"}).json()["total"] == 0


def test_search_filters_and_sorts(client):
    years = client.get("/api/v1/papers", params={"year_from": 2024}).json()
    assert years["total"] == 2
    assert [paper["year"] for paper in years["papers"]] == [2025, 2024]

    by_title = client.get("/api/v1/papers", params={"sort": "title"}).json()["papers"]
    assert [paper["title"] for paper in by_title][0] == "A Structured Approach to Things"

    assert client.get("/api/v1/papers", params={"collection": "kitopen:kikit"}).json()["total"] == 1
    assert client.get("/api/v1/papers", params={"researcher": "ada-lovelace-kit"}).json()["total"] == 2


def test_search_refuses_an_unknown_source_and_an_unknown_researcher(client):
    assert client.get("/api/v1/papers", params={"source": "google_scholar_scrape"}).status_code == 422
    assert client.get("/api/v1/papers", params={"researcher": "nobody"}).status_code == 404


def test_limit_is_bounded(client):
    assert client.get("/api/v1/papers", params={"limit": 5000}).status_code == 422


def test_paper_detail_and_provenance(client):
    paper = client.get("/api/v1/papers/doi:10.1/one").json()
    assert paper["doi"] == "10.1/one"
    assert paper["sources"][0]["source"] == "openalex"
    assert paper["field_provenance"]["title"] == "openalex"
    assert "raw_hash" not in json.dumps(paper)


# --------------------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------------------


def test_csv_export_has_no_verification_column(client):
    body = client.get("/api/v1/papers.csv").text
    header = body.splitlines()[0]
    assert "verification" not in header
    assert header.startswith("paper_id,year,title")
    assert len(body.strip().splitlines()) == 4  # header + three papers


def test_bibtex_export(client):
    body = client.get("/api/v1/papers.bib", params={"q": "structured"}).text
    assert body.startswith("@article{")
    assert "title = {A Structured Approach to Things}" in body
    assert "doi = {10.1/one}" in body


# --------------------------------------------------------------------------------------
# Coverage
# --------------------------------------------------------------------------------------


def test_coverage_pivots_sources_and_collections(client):
    coverage = client.get("/api/v1/coverage").json()
    assert coverage["totals"]["papers"] == 4  # per (researcher, paper), so the shared one counts twice
    assert "openalex" in coverage["sources"]
    assert coverage["rows"][0]["per_source"]["openalex"] >= 1


def test_coverage_gaps_lists_the_actual_papers(client):
    gaps = client.get("/api/v1/coverage/gaps", params={"source": "crossref"}).json()
    assert gaps["source"] == "crossref"
    assert gaps["total"] == 4
    assert {paper["title"] for paper in gaps["papers"]}


def test_coverage_gaps_refuses_an_unknown_source(client):
    assert client.get("/api/v1/coverage/gaps", params={"source": "nowhere"}).status_code == 422


# --------------------------------------------------------------------------------------
# Meta and the SPA fallback
# --------------------------------------------------------------------------------------


def test_meta_describes_the_store(client):
    meta = client.get("/api/v1/meta").json()
    assert meta["papers"] == 3
    assert meta["researchers"] == 2
    assert meta["groups"] == ["ess", "robotics-lab"]
    assert "openalex" in meta["sources"]


def test_unbuilt_frontend_says_so_rather_than_500ing(client):
    response = client.get("/")
    assert response.status_code == 503
    assert "npm" in response.text


def test_a_built_frontend_is_served_for_every_non_api_path(store):
    """The SPA routes client-side, so /people/jane-zhang-kit has to reach index.html
    rather than the API's 404."""
    dist = store.web_dist_path
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>", encoding="utf-8")

    client = TestClient(create_app(store))
    for path in ("/", "/papers", "/people/jane-zhang-kit", "/coverage"):
        response = client.get(path)
        assert response.status_code == 200
        assert "<div id=root>" in response.text
    # ...but a real API path still answers as itself.
    assert client.get("/api/v1/meta").json()["papers"] == 3
