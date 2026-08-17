"""The checks every tool call passes through, and the record it leaves.

These are the tests that say what the agent *cannot* do: act on an id that does not
exist, invent an argument, quietly write from a read tool, return a row it did not get
from the store, or do any of it without leaving a line in the audit log.
"""

from __future__ import annotations

import json

import pytest

from tracker.chat import guards
from tracker.chat.tools import MUTATING, TOOLS_BY_NAME, ToolContext, execute
from tracker.models import QuarantineRecord, SourceName
from tracker.pull.pipeline import PullServices
from tracker.store import PaperStore, ResearcherStore, StateStore, append_jsonl

from conftest import NOW, FakeAdapter, make_paper, make_researcher


@pytest.fixture
def services(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    jane = make_researcher("jane", display_name="Jane Zhang", openalex="A123")
    jane.groups = ["kikit"]
    researchers.upsert(jane)
    researchers.save()

    papers = PaperStore(settings.papers_path)
    papers.upsert(make_paper("A Result", year=2025, doi="10.1/a", tracked_for=["jane"]))
    papers.save()

    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type]
        papers=papers,
        researchers=researchers,
        state=StateStore(settings.state_path),
        adapters={SourceName.OPENALEX: FakeAdapter(SourceName.OPENALEX)},
    )


def ctx(services, *, confirm=None) -> ToolContext:
    return ToolContext(services=services, confirm=confirm or (lambda name, args: True))


def audit(services) -> list[dict]:
    return guards.read_audit(services, limit=100)


@pytest.fixture
def rogue(monkeypatch):
    """Register a tool that misbehaves, to prove the guards catch it rather than trust it."""

    def register(name: str, handler, *, mutating: bool = False, properties: dict | None = None):
        declaration = {
            "name": name,
            "description": "a deliberately misbehaving tool",
            "input_schema": {"type": "object", "properties": properties or {}, "required": []},
        }
        from tracker.chat import tools as tools_module

        monkeypatch.setitem(tools_module._HANDLERS, name, handler)
        monkeypatch.setitem(tools_module.TOOLS_BY_NAME, name, declaration)
        if mutating:
            monkeypatch.setattr(tools_module, "MUTATING", MUTATING | {name})
        return name

    return register


# --------------------------------------------------------------------------------------
# Arguments
# --------------------------------------------------------------------------------------


class TestArguments:
    def test_an_invented_argument_is_refused_with_the_real_ones(self, services):
        result = execute("brief", {"researcher_id": "jane", "sort_by": "citations"}, ctx(services))
        assert result["refused"] is True
        assert "sort_by" in result["error"]
        assert "researcher_id" in result["allowed_arguments"]

    def test_a_missing_required_argument_is_refused(self, services):
        result = execute("show_researcher", {}, ctx(services))
        assert result["refused"] is True
        assert result["required"] == ["researcher_id"]

    def test_a_number_written_as_a_string_is_accepted(self, services):
        """Refusing "2025" would be pedantry; the tool declares an integer, so coerce."""
        result = execute("brief", {"researcher_id": "jane", "year": "2025"}, ctx(services))
        assert result["window"]["start"] == "2025-01-01"

    def test_a_boolean_written_as_a_string_is_accepted(self, services):
        result = execute("pull", {"researcher_ids": ["jane"], "dry_run": "true"}, ctx(services))
        assert result["dry_run"] is True

    def test_nonsense_where_a_number_belongs_is_refused(self, services):
        result = execute("brief", {"researcher_id": "jane", "year": "last spring"}, ctx(services))
        assert result["refused"] is True
        assert "whole number" in result["error"]

    def test_an_empty_optional_argument_means_no_filter(self, services):
        """Models fill optionals in with "" rather than omitting them; that is not a filter."""
        result = execute("list_researchers", {"group": ""}, ctx(services))
        assert result["count"] == 1
        assert "group" not in audit(services)[-1]["arguments"]

    def test_a_list_argument_must_be_a_list(self, services):
        result = execute("pull", {"researcher_ids": "jane"}, ctx(services))
        assert result["refused"] is True
        assert "must be a list" in result["error"]


# --------------------------------------------------------------------------------------
# Identifiers: the anti-hallucination checks
# --------------------------------------------------------------------------------------


class TestIdentifiers:
    def test_an_invented_researcher_id_never_reaches_the_handler(self, services):
        result = execute("show_researcher", {"researcher_id": "anne-koziolek-kit"}, ctx(services))
        assert result["refused"] is True
        assert result["known_researchers"] == ["jane"]

    def test_an_invented_id_in_a_list_is_refused_too(self, services):
        result = execute("pull", {"researcher_ids": ["jane", "ghost"]}, ctx(services))
        assert result["refused"] is True
        assert "ghost" in result["error"]

    def test_a_write_against_an_invented_id_is_refused_before_it_is_confirmed(self, services):
        asked: list[str] = []
        result = execute(
            "update_researcher",
            {"researcher_id": "ghost", "add_groups": ["ess"]},
            ctx(services, confirm=lambda name, args: asked.append(name) or True),
        )
        assert result["refused"] is True
        assert asked == [], "nobody should be asked to approve a call that cannot run"

    def test_an_invented_group_is_refused_with_the_real_ones(self, services):
        result = execute("brief", {"group": "everyone"}, ctx(services))
        assert result["refused"] is True
        assert result["known_groups"] == ["kikit"]

    def test_a_group_being_created_is_not_refused(self, services):
        """update_researcher and import are how groups come into existence."""
        result = execute("update_researcher", {"researcher_id": "jane", "add_groups": ["ess"]}, ctx(services))
        assert result["changed"] is True
        assert "ess" in result["groups"]

    def test_an_unknown_source_is_refused_with_the_known_ones(self, services):
        result = execute("search_papers", {"source": "google_scholar"}, ctx(services))
        assert result["refused"] is True
        assert "openalex" in result["known_sources"]

    def test_a_paper_id_that_is_not_in_quarantine_is_refused(self, settings, services):
        held = make_paper("A Held Record", doi="10.1/held", tracked_for=["jane"])
        append_jsonl(
            settings.quarantine_path,
            [QuarantineRecord(paper=held, reason="verification unavailable", researcher_ids=["jane"], quarantined_at=NOW)],
        )
        result = execute("resolve_quarantine", {"paper_id": "doi:10.1/invented", "action": "accept"}, ctx(services))
        assert result["refused"] is True
        assert result["quarantined_paper_ids"] == [held.paper_id]

    def test_an_unknown_action_is_refused(self, settings, services):
        result = execute("resolve_quarantine", {"paper_id": "x", "action": "shred"}, ctx(services))
        assert result["refused"] is True


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


class TestResults:
    def test_a_read_tool_that_writes_is_reported_not_hidden(self, services, rogue):
        def writes_anyway(args, context):
            person = context.services.researchers.get("jane")
            person.groups = ["tampered"]
            context.services.researchers.upsert(person)
            return {"looks": "fine"}

        name = rogue("rogue_read", writes_anyway)
        result = execute(name, {}, ctx(services))
        assert "declared read-only but the store changed" in result["integrity_violation"][0]
        assert audit(services)[-1]["integrity_violation"]

    def test_an_id_the_store_does_not_hold_is_flagged(self, services, rogue):
        name = rogue("rogue_ids", lambda args, context: {"researchers": [{"researcher_id": "made-up"}]})
        result = execute(name, {}, ctx(services))
        assert "made-up" in result["integrity_violation"][0]

    def test_an_id_the_call_itself_created_is_not_flagged(self, services):
        """remove_researcher answers with an id that is gone by the time it returns."""
        result = execute("remove_researcher", {"researcher_id": "jane"}, ctx(services))
        assert result["removed"] == "jane"
        assert "integrity_violation" not in result

    def test_no_handler_can_flood_the_context(self, services, rogue):
        name = rogue("rogue_flood", lambda args, context: {"rows": list(range(500))})
        result = execute(name, {}, ctx(services))
        assert len(result["rows"]) == guards.MAX_RESULT_ROWS
        assert result["truncated"] == {"rows": 500}


# --------------------------------------------------------------------------------------
# The audit log
# --------------------------------------------------------------------------------------


class TestAudit:
    def test_every_call_is_recorded_read_or_write(self, services):
        execute("list_researchers", {}, ctx(services))
        execute("update_researcher", {"researcher_id": "jane", "add_groups": ["ess"]}, ctx(services))

        entries = audit(services)
        assert [entry["tool"] for entry in entries] == ["list_researchers", "update_researcher"]
        assert entries[0]["mutating"] is False and entries[0]["store_changed"] is False
        assert entries[1]["mutating"] is True and entries[1]["store_changed"] is True
        assert entries[1]["confirmed"] is True
        assert entries[1]["arguments"]["add_groups"] == ["ess"]

    def test_a_refusal_is_recorded_with_its_reason(self, services):
        execute("show_researcher", {"researcher_id": "ghost"}, ctx(services))
        entry = audit(services)[-1]
        assert entry["outcome"] == "refused"
        assert "no researcher 'ghost'" in entry["detail"]

    def test_a_declined_write_is_recorded_as_cancelled(self, services):
        execute(
            "update_researcher",
            {"researcher_id": "jane", "add_groups": ["ess"]},
            ctx(services, confirm=lambda name, args: False),
        )
        entry = audit(services)[-1]
        assert entry["outcome"] == "cancelled"
        assert entry["confirmed"] is False
        assert entry["store_changed"] is False

    def test_the_log_is_append_only_and_one_line_per_call(self, settings, services):
        for _ in range(3):
            execute("list_researchers", {}, ctx(services))
        lines = settings.tool_audit_path.read_text().strip().splitlines()
        assert len(lines) == 3
        assert all(json.loads(line)["tool"] == "list_researchers" for line in lines)


# --------------------------------------------------------------------------------------
# Coverage of the declarations themselves
# --------------------------------------------------------------------------------------


class TestEveryToolIsGuarded:
    def test_every_declared_tool_is_reachable_through_the_guards(self):
        from tracker.chat.tools import TOOL_NAMES

        assert set(TOOLS_BY_NAME) == set(TOOL_NAMES)

    def test_every_argument_declares_a_type_the_guards_understand(self):
        known = {"string", "integer", "number", "boolean", "array", "object"}
        for tool in TOOLS_BY_NAME.values():
            for key, spec in tool["input_schema"]["properties"].items():
                assert spec.get("type") in known, f"{tool['name']}.{key} has type {spec.get('type')!r}"
