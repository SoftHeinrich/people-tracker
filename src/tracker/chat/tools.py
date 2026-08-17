"""The tools the chat model is allowed to call.

The surface is deliberately the two jobs this tool exists for and nothing else: keeping
the watchlist and its publication list current, and reporting what the tracked people
have published. Reporting sidelines that the workflow also supports — source coverage,
run history — stay commands (`tracker coverage`, `tracker runs`) rather than tools,
because a surface the agent cannot reach is a surface it cannot get wrong.

Each tool is a thin, typed wrapper over machinery that already exists and is already
tested — the model gets no privileged path into the store. Two properties matter:

* **Bounded results.** Every tool returns a compact dict with a hard limit on rows. A
  tool that could dump the whole store would spend the context window on one question.
* **Declared mutation.** `MUTATING` names the tools that change state or spend real time
  on the network. The agent asks before running those; nothing here decides on its own
  that it may write.

Two tools are shaped by what people actually ask. `brief` answers a question about one
person or one stretch of time in a single call — the papers plus the breakdowns a
follow-up would otherwise need, so "and how many of those were conference papers?" costs
no further round trip. `update_researcher` is the one way a stored record changes:
refreshing ids, stating one that could not be looked up, moving someone between groups.

The disambiguation conversation lives in the chat rather than in a prompt loop:
`search_people` returns candidate clusters with their evidence, the model presents them,
and `add_researcher` commits exactly one identity by id. The model can therefore only
add a person the sources actually returned.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable

from .. import quarantine as quarantine_module
from ..links import missing_ids, profile_links
from ..models import Paper, ResearcherStatus, SourceName
from ..pull.pipeline import PullServices, build_engine, new_payload
from ..report import build_brief
from ..report import collect as collect_recent
from ..report import parse_day, parse_since
from ..resolve.bulk import import_researchers, load_source
from ..resolve.update import EDITABLE_IDS, UpdateError, update_researcher
from . import guards
from ..resolve.candidates import backfill_ids, build_researcher, cluster_candidates, gather_candidates, researcher_id_for, seed_from_id
from ..models import Resolution, ResolutionMethod
from ..sources.base import Hints
from ..textutil import normalize_title
from ..workflow.engine import StageFailure

MAX_ROWS = 50

#: Tools that write to the store, or that take minutes and hit every source.
MUTATING = frozenset(
    {
        "add_researcher",
        "import_list",
        "pull",
        "set_status",
        "update_researcher",
        "remove_researcher",
        "resolve_quarantine",
    }
)


@dataclass(slots=True)
class ToolContext:
    services: PullServices
    #: Called with a one-line description before a mutating tool runs; return False to refuse.
    confirm: Callable[[str, dict[str, Any]], bool] = lambda name, args: True
    #: Called with progress lines from long-running tools.
    report: Callable[[str], None] = lambda message: None


# --------------------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------------------


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {"type": "object", "properties": properties, "required": required or []},
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "list_researchers",
        "List tracked researchers with their ids, groups and paper counts. Omit `group` for everyone.",
        {
            "group": {
                "type": "string",
                "description": (
                    "An existing cohort name, from the snapshot or a previous result. Omit it for everyone; "
                    "there is no group meaning 'all'."
                ),
            }
        },
    ),
    _tool(
        "show_researcher",
        "One researcher in detail: source ids, affiliations, how the identity was resolved, recent papers.",
        {
            "researcher_id": {"type": "string"},
            "limit": {"type": "integer", "description": "How many recent papers (default 10)."},
        },
        ["researcher_id"],
    ),
    _tool(
        "search_papers",
        "Search papers already in the store. All filters are optional and combine.",
        {
            "text": {"type": "string", "description": "Words that must appear in the title."},
            "researcher_id": {"type": "string"},
            "group": {"type": "string"},
            "year_from": {"type": "integer"},
            "year_to": {"type": "integer"},
            "source": {"type": "string", "description": "Only papers this source contributed to."},
            "work_type": {"type": "string"},
            "limit": {"type": "integer"},
        },
    ),
    _tool(
        "recent_papers",
        "Papers first seen recently, grouped by researcher. Use for 'what is new' questions.",
        {
            "since": {"type": "string", "description": "'7d', '2w', '3m' or an ISO date. Default '7d'."},
            "group": {"type": "string"},
            "limit": {"type": "integer"},
        },
    ),
    _tool(
        "brief",
        "One researcher, one period, or one researcher in one period: the papers plus the breakdowns "
        "(per year, type, venue, source, collection, coauthor) needed to answer a specific question "
        "without paging through search_papers. Windows are on publication date, not on when we saw the "
        "record — use recent_papers for 'what is new'.",
        {
            "researcher_id": {"type": "string", "description": "Scope to one person."},
            "group": {"type": "string", "description": "Scope to one cohort instead."},
            "year": {"type": "integer", "description": "Shorthand for a whole calendar year."},
            "since": {"type": "string", "description": "Window start: ISO date, a year, or '6m'/'2y'."},
            "until": {"type": "string", "description": "Window end: ISO date or a year."},
            "limit": {"type": "integer"},
        },
    ),
    _tool(
        "search_people",
        "Search the bibliographic sources for a person who is NOT tracked yet. Returns candidate identities "
        "with evidence (affiliations, recent titles, coauthors). Show these to the user and let them choose; "
        "never guess which one is meant when several are plausible.",
        {
            "name": {"type": "string"},
            "affiliation": {"type": "string"},
            "fields": {"type": "array", "items": {"type": "string"}},
        },
        ["name"],
    ),
    _tool(
        "add_researcher",
        "Add one identity to the watchlist. Use a candidate returned by search_people, or a profile id the user "
        "supplied. Fills in the remaining source ids automatically.",
        {
            "source": {"type": "string", "description": "orcid | openalex | dblp | semantic_scholar"},
            "author_id": {"type": "string", "description": "The id at that source."},
            "groups": {"type": "array", "items": {"type": "string"}},
            "fields": {"type": "array", "items": {"type": "string"}},
            "affiliation": {"type": "string"},
        },
        ["source", "author_id"],
    ),
    _tool(
        "import_list",
        "Import a curated list of researchers from a file path or URL.",
        {
            "location": {"type": "string"},
            "format": {"type": "string", "description": "'simple' or 'kikit'. Default 'simple'."},
            "only_flag": {"type": "string", "description": "Keep entries whose boolean flag of this name is true."},
            "group": {"type": "string"},
            "affiliation": {"type": "string"},
        },
        ["location"],
    ),
    _tool(
        "pull",
        "Fetch new publications from the sources. Minutes, not seconds. Prefer a group or a single researcher over "
        "everyone. Use dry_run to show what would happen without writing.",
        {
            "researcher_ids": {"type": "array", "items": {"type": "string"}},
            "group": {"type": "string"},
            "since": {"type": "string", "description": "ISO date; overrides the stored cursor."},
            "sources": {"type": "array", "items": {"type": "string"}},
            "dry_run": {"type": "boolean"},
        },
    ),
    _tool(
        "update_researcher",
        "Change one researcher's record: refresh their source ids from the sources, state an id nobody "
        "could look up (a KITopen person id), fix an affiliation, or move them between groups. Refreshing "
        "never overwrites an id the record already holds — a source reporting a different id comes back as "
        "a conflict for the user to settle. Report only what `changes` lists as changed; what comes back "
        "under `already_correct` was already true. Does not fetch publications; that is `pull`.",
        {
            "researcher_id": {"type": "string"},
            "refresh_ids": {
                "type": "boolean",
                "description": "Ask the sources for the ids this record is missing. Takes seconds, not minutes.",
            },
            "set_ids": {
                "type": "object",
                "description": (
                    "Ids to set explicitly. Keys: " + ", ".join(sorted(EDITABLE_IDS)) + ". "
                    "Only use values the user gave you or a tool returned."
                ),
                "additionalProperties": {"type": "string"},
            },
            "external_ids": {
                "type": "object",
                "description": "Ids at systems this tool does not pull from, kept for traceability.",
                "additionalProperties": {"type": "string"},
            },
            "add_groups": {"type": "array", "items": {"type": "string"}},
            "remove_groups": {"type": "array", "items": {"type": "string"}},
            "fields": {"type": "array", "items": {"type": "string"}, "description": "Replaces the field list."},
            "affiliation": {"type": "string", "description": "Added as the current affiliation."},
            "display_name": {"type": "string", "description": "The old name is kept as a variant."},
            "status": {"type": "string", "description": "active | paused"},
        },
        ["researcher_id"],
    ),
    _tool(
        "set_status",
        "Pause or resume pulling for one researcher.",
        {"researcher_id": {"type": "string"}, "paused": {"type": "boolean"}},
        ["researcher_id", "paused"],
    ),
    _tool(
        "remove_researcher",
        "Remove someone from the watchlist. Their papers stay in the store unless drop_papers is true.",
        {"researcher_id": {"type": "string"}, "drop_papers": {"type": "boolean"}},
        ["researcher_id"],
    ),
    _tool(
        "list_quarantine",
        "Records the gate refused to commit, with the flags and the reason each was held.",
        {"limit": {"type": "integer"}},
    ),
    _tool(
        "resolve_quarantine",
        "Accept a held record into the store, or discard it. Show the user the record first.",
        {"paper_id": {"type": "string"}, "action": {"type": "string", "description": "accept | discard"}},
        ["paper_id", "action"],
    ),
]

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)
TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


# --------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------


class ToolError(RuntimeError):
    """A tool could not run. Reported back to the model as a tool result, not raised."""


def execute(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """The only way a tool runs. Every call is checked before, after, and recorded.

    The order matters: arguments are validated before the user is asked to confirm
    anything, so nobody is prompted to approve a call that was never going to run; and
    the store is fingerprinted after the confirmation, so the read-only check measures
    the handler and nothing else.
    """
    handler = _HANDLERS.get(name)
    declaration = TOOLS_BY_NAME.get(name)
    if handler is None or declaration is None:
        guards.record(
            ctx.services, tool=name, args=args, mutating=False, confirmed=False,
            outcome="refused", store_changed=False, detail="unknown tool",
        )
        return {"error": f"unknown tool {name!r}", "known_tools": sorted(TOOL_NAMES)}

    mutating = name in MUTATING
    try:
        checked = guards.check_arguments(declaration, args, ctx.services)
    except guards.Refusal as refusal:
        guards.record(
            ctx.services, tool=name, args=args, mutating=mutating, confirmed=False,
            outcome="refused", store_changed=False, detail=refusal.reason,
        )
        return refusal.as_result()

    if mutating and not ctx.confirm(name, checked):
        guards.record(
            ctx.services, tool=name, args=checked, mutating=True, confirmed=False,
            outcome="cancelled", store_changed=False,
        )
        return {"cancelled": True, "detail": "the user declined this action"}

    before = guards.snapshot_store(ctx.services)
    try:
        result = handler(checked, ctx)
        outcome = "ok"
    except ToolError as exc:
        result, outcome = {"error": str(exc)}, "error"
    except Exception as exc:  # noqa: BLE001 - the model gets the error and can adapt
        result, outcome = {"error": f"{type(exc).__name__}: {exc}"}, "error"

    after = guards.snapshot_store(ctx.services)
    result, violations = guards.check_result(
        name, result, mutating=mutating, before=before, after=after
    )
    guards.record(
        ctx.services,
        tool=name,
        args=checked,
        mutating=mutating,
        confirmed=mutating,
        outcome=outcome,
        store_changed=before.fingerprint != after.fingerprint,
        detail=str(result.get("error", "")),
        violations=violations,
    )
    return result


def _limit(args: dict[str, Any], default: int = 20) -> int:
    return max(1, min(int(args.get("limit") or default), MAX_ROWS))


def _paper_row(paper: Paper) -> dict[str, Any]:
    return {
        "paper_id": paper.paper_id,
        "title": paper.title,
        "year": paper.year,
        "venue": (paper.venue.short_name or paper.venue.name) if paper.venue else None,
        "work_type": str(paper.work_type),
        "doi": paper.ids.doi,
        "authors": [author.name for author in paper.authors[:6]],
        "sources": sorted(str(source) for source in paper.source_names()),
        "collections": paper.collections,
        "verification": str(paper.verification.status),
    }


# -- read tools --------------------------------------------------------------------


def _list_researchers(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    group = args.get("group")
    # A group nobody is in never reaches here: `guards` refuses it with the list of real
    # group names, because an empty result reads exactly like an empty watchlist.
    people = [r for r in ctx.services.researchers.all() if not group or group in r.groups]
    return {
        "count": len(people),
        "researchers": [
            {
                "researcher_id": r.researcher_id,
                "name": r.display_name,
                "groups": r.groups,
                "status": str(r.status),
                "paper_count": len(ctx.services.papers.for_researcher(r.researcher_id)),
                "ids": r.ids.model_dump(exclude_none=True),
                "last_pull_at": r.last_pull_at.isoformat() if r.last_pull_at else None,
            }
            for r in people
        ],
    }


def _show_researcher(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    researcher = ctx.services.researchers.get(args["researcher_id"])
    if researcher is None:
        raise ToolError(f"no researcher {args['researcher_id']!r}; use list_researchers to see the ids")
    corpus = sorted(
        ctx.services.papers.for_researcher(researcher.researcher_id),
        key=lambda paper: (paper.publication_date or date(paper.year, 1, 1)),
        reverse=True,
    )
    return {
        "researcher_id": researcher.researcher_id,
        "name": researcher.display_name,
        "name_variants": researcher.name_variants,
        "groups": researcher.groups,
        "status": str(researcher.status),
        "ids": researcher.ids.model_dump(exclude_none=True),
        "links": profile_links(researcher),
        "missing_ids": missing_ids(researcher),
        "external_ids": researcher.external_ids,
        "affiliations": [a.name for a in researcher.affiliations],
        "fields": researcher.fields,
        "added_from": researcher.added_by_input,
        "resolution": {
            "method": str(researcher.resolution.method),
            "confidence": researcher.resolution.confidence,
            "evidence": researcher.resolution.evidence[:6],
        },
        "paper_count": len(corpus),
        "recent_papers": [_paper_row(paper) for paper in corpus[: _limit(args, 10)]],
    }


def _search_papers(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    papers = ctx.services.papers.all()
    group = args.get("group")
    if group:
        wanted = {r.researcher_id for r in ctx.services.researchers.all() if group in r.groups}
        papers = [paper for paper in papers if wanted & set(paper.tracked_for)]
    if args.get("researcher_id"):
        papers = [paper for paper in papers if args["researcher_id"] in paper.tracked_for]
    if args.get("text"):
        needle = normalize_title(args["text"])
        terms = needle.split()
        papers = [paper for paper in papers if all(term in paper.title_norm for term in terms)]
    if args.get("year_from"):
        papers = [paper for paper in papers if paper.year >= int(args["year_from"])]
    if args.get("year_to"):
        papers = [paper for paper in papers if paper.year <= int(args["year_to"])]
    if args.get("source"):
        source = SourceName(args["source"])
        papers = [paper for paper in papers if source in paper.source_names()]
    if args.get("work_type"):
        papers = [paper for paper in papers if str(paper.work_type) == args["work_type"]]

    papers.sort(key=lambda paper: (-paper.year, paper.title))
    limit = _limit(args)
    return {"matched": len(papers), "showing": min(limit, len(papers)), "papers": [_paper_row(p) for p in papers[:limit]]}


def _recent_papers(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    cutoff = parse_since(args.get("since") or "7d")
    grouped = collect_recent(ctx.services.papers, ctx.services.researchers, cutoff)
    group = args.get("group")
    if group:
        wanted = {r.researcher_id for r in ctx.services.researchers.all() if group in r.groups}
        grouped = {key: value for key, value in grouped.items() if key in wanted}

    limit = _limit(args)
    total = sum(len(items) for items in grouped.values())
    return {
        "since": cutoff.date().isoformat(),
        "total": total,
        "by_researcher": {
            key: [_paper_row(paper) for paper in items[:limit]] for key, items in grouped.items() if items
        },
    }


def _brief(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if args.get("year"):
        year = int(args["year"])
        start, end = date(year, 1, 1), date(year, 12, 31)
    else:
        try:
            start, end = parse_day(args.get("since")), parse_day(args.get("until"))
        except ValueError as exc:
            raise ToolError(f"could not read the window: {exc}") from exc
        # 'until: 2024' means the end of 2024, not its first day.
        if end is not None and str(args.get("until", "")).strip().isdigit():
            end = date(end.year, 12, 31)

    try:
        brief = build_brief(
            ctx.services.papers,
            ctx.services.researchers,
            researcher_id=args.get("researcher_id"),
            group=args.get("group"),
            start=start,
            end=end,
        )
    except LookupError as exc:
        raise ToolError(f"{exc}; use list_researchers to see the ids and groups") from exc

    limit = _limit(args)
    return {
        "scope": brief.scope,
        "researchers": brief.researcher_ids[:MAX_ROWS],
        "window": {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None},
        "papers_in_window": brief.total,
        "papers_tracked_overall": brief.corpus_size,
        "first_seen_in_window": brief.newly_seen,
        "by_year": brief.by_year(),
        "by_work_type": brief.by_work_type(),
        "by_venue": brief.by_venue(),
        "by_source": brief.by_source(),
        "by_verification": brief.by_verification(),
        "collections": brief.collections(),
        "top_coauthors": brief.coauthors(),
        "open_access": brief.open_access(),
        "citations_total": brief.citations(),
        "last_pull": {
            rid: pulled.isoformat(timespec="seconds") if pulled else None
            for rid, pulled in list(brief.last_pull.items())[:MAX_ROWS]
        },
        "showing": min(limit, brief.total),
        "papers": [_paper_row(paper) for paper in brief.papers[:limit]],
    }


def _list_quarantine(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    records = quarantine_module.load(ctx.services.settings)
    limit = _limit(args)
    return {
        "count": len(records),
        "records": [
            {
                "paper_id": record.paper.paper_id,
                "title": record.paper.title,
                "year": record.paper.year,
                "researchers": record.researcher_ids,
                "reason": record.reason,
                "flags": [f"{flag.code}: {flag.detail}" for flag in record.paper.flags],
                "authors": [author.name for author in record.paper.authors[:6]],
            }
            for record in records[:limit]
        ],
    }


def _search_people(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    hints = Hints(affiliation=args.get("affiliation"), fields=list(args.get("fields") or []))
    candidates, errors = gather_candidates(args["name"], hints, ctx.services.adapters)
    clusters = cluster_candidates(candidates)
    return {
        "query": args["name"],
        "source_errors": errors,
        "candidates": [
            {
                "index": index,
                **cluster.as_dict(),
                "add_with": _add_arguments(cluster),
            }
            for index, cluster in enumerate(clusters[:10])
        ],
    }


def _add_arguments(cluster) -> dict[str, str] | None:
    """The exact `add_researcher` arguments for this candidate, so nothing is retyped."""
    ids = cluster.ids()
    for source, value in (
        ("orcid", ids.orcid),
        ("openalex", ids.openalex),
        ("dblp", ids.dblp),
        ("semantic_scholar", ids.semantic_scholar),
    ):
        if value:
            return {"source": source, "author_id": value}
    return None


# -- mutating tools ----------------------------------------------------------------


def _add_researcher(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    services = ctx.services
    try:
        source = SourceName(args["source"])
    except ValueError as exc:
        raise ToolError(f"unknown source {args['source']!r}") from exc
    if source not in services.adapters:
        raise ToolError(f"no adapter for {source}")

    ctx.report(f"looking up {source} author {args['author_id']}...")
    cluster = seed_from_id(source, str(args["author_id"]), services.adapters)
    hints = Hints(affiliation=args.get("affiliation"), fields=list(args.get("fields") or []))
    notes = backfill_ids(cluster, services.adapters, hints)

    existing = next(
        (
            person
            for person in services.researchers.all()
            if any(
                getattr(person.ids, key) == value
                for key, value in cluster.ids().model_dump(exclude_none=True).items()
            )
        ),
        None,
    )
    now = datetime.now(timezone.utc)
    resolution = Resolution(
        method=ResolutionMethod.MANUAL,
        confidence=1.0,
        evidence=cluster.evidence_lines(),
        alternatives_rejected=notes,
        resolved_at=now,
    )

    if existing is not None:
        for key, value in cluster.ids().model_dump(exclude_none=True).items():
            if getattr(existing.ids, key) is None:
                setattr(existing.ids, key, value)
        existing.groups = sorted(set(existing.groups) | set(args.get("groups") or []))
        existing.resolution = resolution
        services.researchers.upsert(existing)
        services.researchers.save()
        return {"already_tracked": True, "researcher_id": existing.researcher_id, "ids": existing.ids.model_dump(exclude_none=True)}

    researcher = build_researcher(
        cluster,
        researcher_id=researcher_id_for(cluster, {r.researcher_id for r in services.researchers.all()}),
        raw_input=f"chat:{source}:{args['author_id']}",
        resolution=resolution,
        added_at=now,
        hints=hints,
    )
    researcher.groups = sorted(set(args.get("groups") or []))
    services.researchers.upsert(researcher)
    services.researchers.save()
    return {
        "added": True,
        "researcher_id": researcher.researcher_id,
        "name": researcher.display_name,
        "ids": researcher.ids.model_dump(exclude_none=True),
        "affiliations": [a.name for a in researcher.affiliations],
        "notes": notes,
        "next_step": "run pull for this researcher to fetch their publications",
    }


def _import_list(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    text = load_source(str(args["location"]))
    result = import_researchers(
        text,
        adapters=ctx.services.adapters,
        researchers=ctx.services.researchers,
        source_format=args.get("format") or "simple",
        affiliation=args.get("affiliation"),
        only_flag=args.get("only_flag"),
        group=args.get("group"),
        source_label=str(args["location"]),
        on_progress=lambda key: ctx.report(f"resolving {key}..."),
    )
    return {
        "added": [r.researcher_id for r in result.added],
        "updated": [r.researcher_id for r in result.updated],
        "skipped": [{"entry": key, "reason": reason} for key, reason in result.skipped],
    }


def _pull(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    services = ctx.services
    group = args.get("group")
    targets = list(args.get("researcher_ids") or [])
    if not targets:
        targets = [
            r.researcher_id
            for r in services.researchers.all()
            if r.status == ResearcherStatus.ACTIVE and (not group or group in r.groups)
        ]
    if not targets:
        raise ToolError("nobody to pull for; add researchers first or check the group name")

    people = [services.researchers.get(rid) for rid in targets]
    missing = [rid for rid, person in zip(targets, people) if person is None]
    sources = [SourceName(value) for value in (args.get("sources") or [])] or None
    since = date.fromisoformat(args["since"]) if args.get("since") else None

    ctx.report(f"pulling for {len(targets) - len(missing)} researcher(s); this takes a few minutes...")
    payload = new_payload(researchers=[p for p in people if p is not None], sources=sources, since=since)
    try:
        run, _ = build_engine(services, on_progress=_progress_reporter(ctx)).start(
            payload, dry_run=bool(args.get("dry_run"))
        )
    except StageFailure as exc:
        return {"failed": True, "stage": exc.stage_name, "detail": str(exc), "resume_with": exc.run_id}

    return {
        "run_id": run.run_id,
        "dry_run": run.dry_run,
        "summary": run.summary,
        "unknown_researchers": missing,
        "degraded": run.degraded,
        "problems": [error for stage in run.stages for error in stage.errors][:5],
        "per_stage": {stage.name: stage.counts for stage in run.stages if stage.counts},
    }


def _update_researcher(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    services = ctx.services
    researcher = services.researchers.get(args["researcher_id"])
    if researcher is None:
        raise ToolError(f"no researcher {args['researcher_id']!r}; use list_researchers to see the ids")

    try:
        result = update_researcher(
            researcher,
            researchers=services.researchers,
            adapters=services.adapters,
            refresh_ids=bool(args.get("refresh_ids")),
            set_ids=args.get("set_ids") or None,
            external_ids=args.get("external_ids") or None,
            add_groups=list(args.get("add_groups") or []),
            remove_groups=list(args.get("remove_groups") or []),
            fields=list(args["fields"]) if args.get("fields") is not None else None,
            affiliation=args.get("affiliation"),
            display_name=args.get("display_name"),
            status=args.get("status"),
            on_progress=ctx.report,
        )
    except UpdateError as exc:
        raise ToolError(str(exc)) from exc

    return {
        "researcher_id": researcher.researcher_id,
        "changed": result.changed,
        "changes": result.changes,
        "already_correct": result.already_correct,
        "conflicts": result.conflicts,
        "notes": result.notes[:10],
        "refreshed_from_sources": result.refreshed,
        "ids": researcher.ids.model_dump(exclude_none=True),
        "groups": researcher.groups,
        "status": str(researcher.status),
        "next_step": (
            "an id was added, so a pull for this researcher will now reach a source it could not before"
            if any(change.startswith("ids.") for change in result.changes)
            else None
        ),
    }


def _progress_reporter(ctx: ToolContext, every: float = 15.0):
    """Turn stage progress into occasional chat notices.

    Every step would be thousands of lines; one every fifteen seconds is enough for a
    person to see that the run is alive and roughly where it is.
    """
    import time

    state = {"last": 0.0, "stage": ""}

    def report(stage: str, done: int, total: int, detail: str = "") -> None:
        now = time.monotonic()
        first_of_stage = stage != state["stage"]
        if not first_of_stage and now - state["last"] < every and done != total:
            return
        state["last"], state["stage"] = now, stage
        share = f"{done}/{total}" if total else str(done)
        ctx.report(f"{stage}: {share}" + (f"  {detail}" if detail else ""))

    return report


def _set_status(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    researcher = ctx.services.researchers.get(args["researcher_id"])
    if researcher is None:
        raise ToolError(f"no researcher {args['researcher_id']!r}")
    researcher.status = ResearcherStatus.PAUSED if args["paused"] else ResearcherStatus.ACTIVE
    ctx.services.researchers.upsert(researcher)
    ctx.services.researchers.save()
    return {"researcher_id": researcher.researcher_id, "status": str(researcher.status)}


def _remove_researcher(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    services = ctx.services
    removed = services.researchers.remove(args["researcher_id"])
    if removed is None:
        raise ToolError(f"no researcher {args['researcher_id']!r}")
    services.researchers.save()

    dropped = 0
    if args.get("drop_papers"):
        for paper in services.papers.for_researcher(args["researcher_id"]):
            paper.tracked_for = [rid for rid in paper.tracked_for if rid != args["researcher_id"]]
            if paper.tracked_for:
                services.papers.upsert(paper)
            else:
                services.papers.remove(paper.paper_id)
                dropped += 1
        services.papers.save()
    return {"removed": removed.researcher_id, "papers_dropped": dropped}


def _resolve_quarantine(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    outcome = quarantine_module.resolve(
        ctx.services.settings, ctx.services.papers, str(args["paper_id"]), str(args["action"])
    )
    return {"paper_id": outcome.paper_id, "action": outcome.action, "title": outcome.title}


_HANDLERS: dict[str, Callable[[dict[str, Any], ToolContext], dict[str, Any]]] = {
    "list_researchers": _list_researchers,
    "show_researcher": _show_researcher,
    "search_papers": _search_papers,
    "recent_papers": _recent_papers,
    "brief": _brief,
    "search_people": _search_people,
    "add_researcher": _add_researcher,
    "import_list": _import_list,
    "pull": _pull,
    "update_researcher": _update_researcher,
    "set_status": _set_status,
    "remove_researcher": _remove_researcher,
    "list_quarantine": _list_quarantine,
    "resolve_quarantine": _resolve_quarantine,
}
