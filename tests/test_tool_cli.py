"""`tracker tool` — the tool surface as a host agent sees it.

Claude Code or Codex drives this tool by running commands, not by being our chat loop.
What is under test is that driving it that way is not a way around anything: the same
dispatcher runs, so the same argument checks, identifier grounding and audit log apply,
and a write still needs a human — an agent running unattended cannot approve its own.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from tracker.chat.guards import read_audit
from tracker.cli import app
from tracker.pull.pipeline import PullServices
from tracker.store import ResearcherStore

from conftest import make_researcher

runner = CliRunner()


@pytest.fixture
def watchlist(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    jane = make_researcher("jane", display_name="Jane Zhang", openalex="A123")
    jane.groups = ["round-one"]
    researchers.upsert(jane)
    researchers.save()
    return PullServices.build(settings)


def run(*args) -> tuple[int, dict]:
    """Run the command; parse stdout as the JSON result it promises to be."""
    result = runner.invoke(app, list(args))
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {"_stdout": result.stdout}
    return result.exit_code, payload


class TestListing:
    def test_tools_lists_every_tool_and_marks_the_writes(self, watchlist):
        result = runner.invoke(app, ["tools"])
        assert result.exit_code == 0
        assert "-  list_researchers" in result.stdout
        assert "w  update_researcher" in result.stdout

    def test_schemas_are_machine_readable(self, watchlist):
        result = runner.invoke(app, ["tools", "--schemas"])
        payload = json.loads(result.stdout)
        names = {tool["name"] for tool in payload["tools"]}
        assert "brief" in names
        assert set(payload["mutating"]) <= names
        for tool in payload["tools"]:
            assert tool["input_schema"]["type"] == "object"


class TestReads:
    def test_a_read_returns_json_and_exits_zero(self, watchlist):
        code, payload = run("tool", "list_researchers")
        assert code == 0
        assert payload["count"] == 1
        assert payload["researchers"][0]["researcher_id"] == "jane"

    def test_arguments_are_passed_through(self, watchlist):
        code, payload = run("tool", "list_researchers", "--args", '{"group": "round-one"}')
        assert code == 0 and payload["count"] == 1

    def test_stdout_is_only_the_result(self, watchlist):
        # A host agent pipes this into a JSON parser, so nothing else may share stdout.
        result = runner.invoke(app, ["tool", "list_researchers"])
        json.loads(result.stdout)


class TestRefusals:
    def test_an_unknown_tool_names_the_ones_that_exist(self, watchlist):
        code, payload = run("tool", "make_coffee")
        assert code == 1
        assert "unknown tool" in payload["error"]
        assert "brief" in payload["known_tools"]

    def test_an_unknown_id_comes_back_with_the_valid_set(self, watchlist):
        code, payload = run("tool", "show_researcher", "--args", '{"researcher_id": "jane-zhang"}')
        assert code == 1
        assert payload["refused"] is True
        assert payload["known_researchers"] == ["jane"]

    def test_an_invented_argument_is_named(self, watchlist):
        code, payload = run("tool", "list_researchers", "--args", '{"cohort": "round-one"}')
        assert code == 1
        assert "no argument(s) ['cohort']" in payload["error"]

    def test_malformed_json_is_a_usage_error_not_a_refusal(self, watchlist):
        code, payload = run("tool", "list_researchers", "--args", "{group: round-one}")
        assert code == 2
        assert "not valid JSON" in payload["error"]

    def test_arguments_must_be_an_object(self, watchlist):
        code, payload = run("tool", "list_researchers", "--args", '["round-one"]')
        assert code == 2
        assert "must be a JSON object" in payload["error"]


class TestWrites:
    def test_an_unattended_write_is_refused_without_yes(self, watchlist, settings):
        code, payload = run("tool", "set_status", "--args", '{"researcher_id": "jane", "paused": true}')
        assert code == 1
        assert payload["cancelled"] is True
        assert str(ResearcherStore.load(settings.researchers_path).get("jane").status) == "active"

    def test_yes_states_that_the_user_agreed(self, watchlist, settings):
        code, payload = run("tool", "set_status", "--args", '{"researcher_id": "jane", "paused": true}', "--yes")
        assert code == 0
        assert payload["status"] == "paused"
        assert str(ResearcherStore.load(settings.researchers_path).get("jane").status) == "paused"

    def test_a_write_that_cannot_run_is_refused_before_it_is_approved(self, watchlist):
        # No confirmation prompt should ever describe a call that was never going to run.
        code, payload = run("tool", "set_status", "--args", '{"researcher_id": "nobody", "paused": true}', "--yes")
        assert code == 1
        assert payload["refused"] is True


class TestAudit:
    def test_every_call_is_recorded_whichever_loop_asked(self, watchlist, settings):
        run("tool", "list_researchers")
        run("tool", "show_researcher", "--args", '{"researcher_id": "nobody"}')
        run("tool", "set_status", "--args", '{"researcher_id": "jane", "paused": true}', "--yes")

        entries = read_audit(PullServices.build(settings))
        assert [entry["tool"] for entry in entries] == [
            "list_researchers",
            "show_researcher",
            "set_status",
        ]
        assert [entry["outcome"] for entry in entries] == ["ok", "refused", "ok"]
        assert entries[-1]["mutating"] is True and entries[-1]["store_changed"] is True


# --------------------------------------------------------------------------------------
# The entry point itself
# --------------------------------------------------------------------------------------


def test_version_flag_reports_the_package_version():
    from tracker import __version__

    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_the_console_entry_point_still_runs_the_app():
    """`cli.main` wraps `app()` to turn a Ctrl-C into exit 130. A Typer callback named
    `main` would silently replace it and leave `python -m tracker.cli` dispatching
    nothing — which is exactly what happened once."""
    import inspect

    from tracker import cli

    assert "app()" in inspect.getsource(cli.main)


def test_the_read_only_portal_and_prune_are_registered():
    result = runner.invoke(app, ["--help"])
    assert "serve" in result.output
    assert "prune" in result.output
