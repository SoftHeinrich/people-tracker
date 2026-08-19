"""A read-only HTTP surface over the store, and the SPA that renders it.

This is the third driver, and unlike `tracker chat` and `tracker tool` it does *not*
go through `chat.tools.execute`. The dispatcher exists to constrain a model: it catches
invented arguments, grounds identifiers a model may have hallucinated, bounds results a
model would otherwise pour into its own context, and records what the model did. A typed
HTTP handler has none of those failure modes — FastAPI rejects a malformed query before
a handler runs — and it needs `coverage`, which is deliberately not a tool. So the
invariant is narrower than it was: *every model-driven call goes through one dispatcher*.
This layer reads `report`, `coverage` and the stores directly, and writes nothing at all.

Nothing here can mutate the store. There is no POST, no PUT, no DELETE: a change is a
mail to the maintainer, who makes it in the CLI where the confirmation lives.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Settings, load_settings
from ..coverage import all_collections
from ..coverage import collect as collect_coverage
from ..models import Paper, SourceName
from ..report import build_brief, in_period, parse_day
from ..store import PaperStore, ResearcherStore
from .schema import (
    BreakdownsOut,
    BriefOut,
    CoverageOut,
    CoverageRowOut,
    GapPaperOut,
    GapsOut,
    MetaOut,
    PaperOut,
    PaperPage,
    ResearcherOut,
    paper_out,
    researcher_out,
)

log = logging.getLogger("tracker.api")

MAX_LIMIT = 200


class _Stores:
    """Store access for one request.

    Both files are re-read per request. Measured on the store this was built against
    (2583 papers, 12.6 MB) that is ~195 ms and ~60 MB per call, which is fine for a
    reading group and not fine for a crawler. It is a deliberate, provisional choice:
    revisit it — an in-process cache keyed on mtime, or a SQLite read model written by
    the pull — when p95 request time crosses 500 ms or the store passes 10k papers.
    The request log exists to tell you when that happens.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def papers(self) -> PaperStore:
        return PaperStore.load(self.settings.papers_path)

    def researchers(self) -> ResearcherStore:
        return ResearcherStore.load(self.settings.researchers_path)


def _matches(paper: Paper, needle: str) -> bool:
    if not needle:
        return True
    haystack = " ".join(
        part
        for part in (
            paper.title,
            paper.abstract or "",
            paper.venue.name if paper.venue else "",
            paper.venue.short_name if paper.venue and paper.venue.short_name else "",
            paper.ids.doi or "",
            " ".join(author.name for author in paper.authors),
        )
        if part
    ).lower()
    return all(term in haystack for term in needle.lower().split())


def _bibtex_key(paper: Paper) -> str:
    surname = paper.first_author_surname or "anon"
    word = next((w for w in re.findall(r"[A-Za-z]+", paper.title) if len(w) > 3), "work")
    return re.sub(r"[^A-Za-z0-9]", "", f"{surname}{paper.year}{word}").lower()


def _bibtex(papers: list[Paper]) -> str:
    """Enough BibTeX to paste into a report; not a replacement for the publisher's."""
    types = {
        "journal-article": "article",
        "conference-paper": "inproceedings",
        "book-chapter": "incollection",
        "book": "book",
        "thesis": "phdthesis",
        "preprint": "misc",
    }
    out: list[str] = []
    for paper in papers:
        entry = types.get(str(paper.work_type), "misc")
        lines = [f"@{entry}{{{_bibtex_key(paper)},"]
        lines.append(f"  title = {{{paper.title}}},")
        if paper.authors:
            lines.append("  author = {" + " and ".join(author.name for author in paper.authors) + "},")
        lines.append(f"  year = {{{paper.year}}},")
        if paper.venue:
            field = "journal" if entry == "article" else "booktitle"
            lines.append(f"  {field} = {{{paper.venue.name}}},")
            if paper.venue.volume:
                lines.append(f"  volume = {{{paper.venue.volume}}},")
            if paper.venue.pages:
                lines.append(f"  pages = {{{paper.venue.pages}}},")
            if paper.venue.publisher:
                lines.append(f"  publisher = {{{paper.venue.publisher}}},")
        if paper.ids.doi:
            lines.append(f"  doi = {{{paper.ids.doi}}},")
        if paper.ids.arxiv_id:
            lines.append(f"  eprint = {{{paper.ids.arxiv_id}}},")
        lines.append("}")
        out.append("\n".join(lines))
    return "\n\n".join(out) + ("\n" if out else "")


def _csv(papers: list[Paper]) -> str:
    """One row per paper. No verification column: see `schema` for why."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["paper_id", "year", "title", "authors", "venue", "work_type", "doi", "arxiv_id", "open_access", "citations", "sources"]
    )
    for paper in papers:
        writer.writerow(
            [
                paper.paper_id,
                paper.year,
                paper.title,
                "; ".join(author.name for author in paper.authors),
                (paper.venue.short_name or paper.venue.name) if paper.venue else "",
                str(paper.work_type),
                paper.ids.doi or "",
                paper.ids.arxiv_id or "",
                "yes" if paper.open_access.is_oa else "no",
                paper.citations.count,
                " ".join(sorted(str(source) for source in paper.source_names())),
            ]
        )
    return buffer.getvalue()


def create_app(settings: Settings | None = None) -> Any:
    """Build the ASGI app. Imports FastAPI lazily so the CLI works without the extra."""
    try:
        from fastapi import FastAPI, HTTPException, Query, Request, Response
        from fastapi.responses import FileResponse, PlainTextResponse
        from fastapi.staticfiles import StaticFiles
    except ModuleNotFoundError as exc:  # pragma: no cover - exercised by `tracker serve`
        raise RuntimeError(
            "the web extra is not installed; run: pip install -e '.[web]'"
        ) from exc

    from .. import __version__

    settings = settings or load_settings()
    stores = _Stores(settings)

    app = FastAPI(
        title="people_tracker",
        version=__version__,
        summary="What a watchlist of researchers published, and where each record came from.",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    @app.middleware("http")
    async def observe(request: Request, call_next):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - started) * 1000
        log.info(
            "%s %s %s %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        # The site is about named people and is not meant to be the first search result
        # for any of them. Indexing is refused at the header as well as in robots.txt,
        # because a linked page is reachable without the file ever being read.
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    # ----------------------------------------------------------------------------------
    # Meta
    # ----------------------------------------------------------------------------------

    @app.get("/api/v1/meta", response_model=MetaOut, tags=["meta"])
    def meta() -> MetaOut:
        researchers = stores.researchers()
        papers = stores.papers()
        pulls = [person.last_pull_at for person in researchers.all() if person.last_pull_at]
        return MetaOut(
            version=__version__,
            papers=len(papers),
            researchers=len(researchers),
            groups=sorted({group for person in researchers.all() for group in person.groups}),
            sources=sorted({str(source) for paper in papers.all() for source in paper.source_names()}),
            last_pull_at=max(pulls) if pulls else None,
            contact_email=settings.contact_email,
        )

    @app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
    def robots() -> str:
        return "User-agent: *\nDisallow: /\n"

    # ----------------------------------------------------------------------------------
    # Researchers
    # ----------------------------------------------------------------------------------

    @app.get("/api/v1/researchers", response_model=list[ResearcherOut], tags=["researchers"])
    def list_researchers(
        group: str | None = Query(None, description="Limit to one cohort."),
        q: str | None = Query(None, description="Substring of the name."),
    ) -> list[ResearcherOut]:
        people = stores.researchers().all()
        if group:
            people = [person for person in people if group in person.groups]
        if q:
            needle = q.lower()
            people = [
                person
                for person in people
                if needle in person.display_name.lower()
                or any(needle in variant.lower() for variant in person.name_variants)
            ]
        people.sort(key=lambda person: person.display_name)
        return [researcher_out(person, with_evidence=False) for person in people]

    @app.get("/api/v1/researchers/{researcher_id}", response_model=ResearcherOut, tags=["researchers"])
    def show_researcher(researcher_id: str) -> ResearcherOut:
        person = stores.researchers().get(researcher_id)
        if person is None:
            raise HTTPException(status_code=404, detail=f"no researcher {researcher_id!r}")
        return researcher_out(person)

    @app.get("/api/v1/researchers/{researcher_id}/brief", response_model=BriefOut, tags=["researchers"])
    def researcher_brief(
        researcher_id: str,
        year: int | None = Query(None, ge=1500, le=2200, description="Shorthand for a whole calendar year."),
        start: str | None = Query(None, description="ISO date, a year, or '2y'."),
        end: str | None = Query(None, description="ISO date, a year, or '7d'."),
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> BriefOut:
        return _brief(researcher_id=researcher_id, group=None, year=year, start=start, end=end, limit=limit, offset=offset)

    @app.get("/api/v1/groups/{group}/brief", response_model=BriefOut, tags=["groups"])
    def group_brief(
        group: str,
        year: int | None = Query(None, ge=1500, le=2200),
        start: str | None = Query(None),
        end: str | None = Query(None),
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> BriefOut:
        return _brief(researcher_id=None, group=group, year=year, start=start, end=end, limit=limit, offset=offset)

    def _brief(
        *,
        researcher_id: str | None,
        group: str | None,
        year: int | None,
        start: str | None,
        end: str | None,
        limit: int,
        offset: int,
    ) -> BriefOut:
        if year is not None:
            window_start: date | None = date(year, 1, 1)
            window_end: date | None = date(year, 12, 31)
        else:
            try:
                window_start, window_end = parse_day(start), parse_day(end)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"unparseable window: {exc}") from exc

        try:
            brief = build_brief(
                stores.papers(),
                stores.researchers(),
                researcher_id=researcher_id,
                group=group,
                start=window_start,
                end=window_end,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        page = brief.papers[offset : offset + limit]
        return BriefOut(
            scope=brief.scope,
            researcher_ids=brief.researcher_ids,
            start=brief.start,
            end=brief.end,
            total=brief.total,
            corpus_size=brief.corpus_size,
            newly_seen=brief.newly_seen,
            last_pull=brief.last_pull,
            breakdowns=BreakdownsOut(
                by_year={str(year): count for year, count in brief.by_year().items()},
                by_work_type=brief.by_work_type(),
                by_venue=brief.by_venue(),
                by_source=brief.by_source(),
                by_collection=brief.collections(),
                coauthors=brief.coauthors(),
                open_access=brief.open_access(),
                citations=brief.citations(),
            ),
            papers=[paper_out(paper) for paper in page],
            limit=limit,
            offset=offset,
        )

    # ----------------------------------------------------------------------------------
    # Papers
    # ----------------------------------------------------------------------------------

    def _select(
        q: str | None,
        researcher: str | None,
        group: str | None,
        year_from: int | None,
        year_to: int | None,
        source: str | None,
        work_type: str | None,
        collection: str | None,
        sort: str,
    ) -> list[Paper]:
        papers = stores.papers()
        researchers = stores.researchers()

        if researcher:
            if researchers.get(researcher) is None:
                raise HTTPException(status_code=404, detail=f"no researcher {researcher!r}")
            selected = {paper.paper_id: paper for paper in papers.for_researcher(researcher)}
        elif group:
            members = [person for person in researchers.all() if group in person.groups]
            if not members:
                raise HTTPException(status_code=404, detail=f"no researcher is in group {group!r}")
            selected = {
                paper.paper_id: paper
                for person in members
                for paper in papers.for_researcher(person.researcher_id)
            }
        else:
            selected = {paper.paper_id: paper for paper in papers.all()}

        if source:
            try:
                wanted = SourceName(source)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"unknown source {source!r}") from exc
            selected = {pid: p for pid, p in selected.items() if wanted in p.source_names()}
        if work_type:
            selected = {pid: p for pid, p in selected.items() if str(p.work_type) == work_type}
        if collection:
            selected = {pid: p for pid, p in selected.items() if collection in p.collections}

        start = date(year_from, 1, 1) if year_from else None
        end = date(year_to, 12, 31) if year_to else None
        rows = [
            paper
            for paper in selected.values()
            if (start is None and end is None or in_period(paper, start, end)) and _matches(paper, q or "")
        ]

        if sort == "citations":
            rows.sort(key=lambda paper: paper.citations.count, reverse=True)
        elif sort == "title":
            rows.sort(key=lambda paper: paper.title.lower())
        elif sort == "first_seen":
            rows.sort(key=lambda paper: paper.first_seen, reverse=True)
        else:
            rows.sort(key=lambda paper: (paper.publication_date or date(paper.year, 12, 31)), reverse=True)
        return rows

    @app.get("/api/v1/papers", response_model=PaperPage, tags=["papers"])
    def search_papers(
        q: str | None = Query(None, description="All terms must appear in title, abstract, venue, DOI or an author name."),
        researcher: str | None = Query(None),
        group: str | None = Query(None),
        year_from: int | None = Query(None, ge=1500, le=2200),
        year_to: int | None = Query(None, ge=1500, le=2200),
        source: str | None = Query(None),
        work_type: str | None = Query(None),
        collection: str | None = Query(None),
        sort: str = Query("date", pattern="^(date|citations|title|first_seen)$"),
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> PaperPage:
        rows = _select(q, researcher, group, year_from, year_to, source, work_type, collection, sort)
        return PaperPage(
            total=len(rows),
            limit=limit,
            offset=offset,
            papers=[paper_out(paper) for paper in rows[offset : offset + limit]],
        )

    @app.get("/api/v1/papers.csv", response_class=PlainTextResponse, tags=["papers"])
    def export_csv(
        q: str | None = Query(None),
        researcher: str | None = Query(None),
        group: str | None = Query(None),
        year_from: int | None = Query(None, ge=1500, le=2200),
        year_to: int | None = Query(None, ge=1500, le=2200),
        source: str | None = Query(None),
        work_type: str | None = Query(None),
        collection: str | None = Query(None),
        sort: str = Query("date", pattern="^(date|citations|title|first_seen)$"),
    ) -> Response:
        rows = _select(q, researcher, group, year_from, year_to, source, work_type, collection, sort)
        return Response(
            content=_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="papers.csv"'},
        )

    @app.get("/api/v1/papers.bib", response_class=PlainTextResponse, tags=["papers"])
    def export_bibtex(
        q: str | None = Query(None),
        researcher: str | None = Query(None),
        group: str | None = Query(None),
        year_from: int | None = Query(None, ge=1500, le=2200),
        year_to: int | None = Query(None, ge=1500, le=2200),
        source: str | None = Query(None),
        work_type: str | None = Query(None),
        collection: str | None = Query(None),
        sort: str = Query("date", pattern="^(date|citations|title|first_seen)$"),
    ) -> Response:
        rows = _select(q, researcher, group, year_from, year_to, source, work_type, collection, sort)
        return Response(
            content=_bibtex(rows),
            media_type="application/x-bibtex; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="papers.bib"'},
        )

    @app.get("/api/v1/papers/{paper_id:path}", response_model=PaperOut, tags=["papers"])
    def show_paper(paper_id: str) -> PaperOut:
        paper = stores.papers().get(paper_id)
        if paper is None:
            raise HTTPException(status_code=404, detail=f"no paper {paper_id!r}")
        return paper_out(paper)

    # ----------------------------------------------------------------------------------
    # Coverage
    # ----------------------------------------------------------------------------------

    @app.get("/api/v1/coverage", response_model=CoverageOut, tags=["coverage"])
    def coverage(
        group: str | None = Query(None),
        since_year: int | None = Query(None, ge=1500, le=2200),
    ) -> CoverageOut:
        entries = collect_coverage(stores.papers(), stores.researchers(), group=group, since_year=since_year)
        if not entries:
            raise HTTPException(status_code=404, detail=f"no researcher is in group {group!r}" if group else "nobody is tracked")
        sources = sorted({source for entry in entries for row in entry.rows for source in row.present}, key=str)
        collections = all_collections(entries)
        rows = [
            CoverageRowOut(
                researcher_id=entry.researcher.researcher_id,
                display_name=entry.researcher.display_name,
                papers=len(entry.rows),
                per_source={str(source): entry.count(source) for source in sources},
                per_collection={label: entry.collection_count(label) for label in collections},
            )
            for entry in entries
        ]
        return CoverageOut(
            group=group,
            since_year=since_year,
            sources=[str(source) for source in sources],
            collections=collections,
            rows=rows,
            totals=CoverageRowOut(
                researcher_id="TOTAL",
                display_name="TOTAL",
                papers=sum(len(entry.rows) for entry in entries),
                per_source={str(source): sum(entry.count(source) for entry in entries) for source in sources},
                per_collection={
                    label: sum(entry.collection_count(label) for entry in entries) for label in collections
                },
            ),
        )

    @app.get("/api/v1/coverage/gaps", response_model=GapsOut, tags=["coverage"])
    def coverage_gaps(
        source: str = Query(..., description="Which source's gaps to list, e.g. 'kitopen'."),
        group: str | None = Query(None),
        since_year: int | None = Query(None, ge=1500, le=2200),
        limit: int = Query(100, ge=1, le=1000),
    ) -> GapsOut:
        try:
            wanted = SourceName(source)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"unknown source {source!r}") from exc
        entries = collect_coverage(stores.papers(), stores.researchers(), group=group, since_year=since_year)
        gaps = [
            GapPaperOut(
                researcher_id=entry.researcher.researcher_id,
                paper_id=row.paper.paper_id,
                title=row.paper.title,
                year=row.paper.year,
                doi=row.paper.ids.doi,
            )
            for entry in entries
            for row in entry.missing_from(wanted)
        ]
        return GapsOut(source=str(wanted), group=group, total=len(gaps), papers=gaps[:limit])

    # ----------------------------------------------------------------------------------
    # The SPA
    # ----------------------------------------------------------------------------------

    dist = settings.web_dist_path
    index = dist / "index.html"
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> Any:
        """Every non-API path renders the SPA, which routes client-side."""
        if index.is_file():
            return FileResponse(index)
        return PlainTextResponse(
            "The frontend is not built. Run `npm --prefix web install && npm --prefix web run build`,\n"
            "or use the API directly at /api/docs.\n",
            status_code=503,
        )

    return app
