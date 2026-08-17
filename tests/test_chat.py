"""The chat front end: the tools it may call, and the loop that calls them.

The model is stubbed throughout. What is under test is what the code does with an
answer — including a wrong one, a refused one, and one that never stops asking.
"""

from __future__ import annotations

import pytest

from tracker.chat.agent import ChatAgent, ChatUnavailable
from tracker.chat.context import build_system_prompt, snapshot
from tracker.chat.tools import MUTATING, TOOL_NAMES, TOOLS, ToolContext, execute
from tracker.llm import Completion, ToolCall
from tracker.models import Flag, FlagCode, FlagSeverity, QuarantineRecord, SourceName, VerificationStatus
from tracker.pull.pipeline import PullServices
from tracker.store import PaperStore, ResearcherStore, StateStore, append_jsonl

from conftest import NOW, FakeAdapter, StubLLM, calls_tool, make_paper, make_researcher, record, says


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


@pytest.fixture
def services(settings) -> PullServices:
    researchers = ResearcherStore(settings.researchers_path)
    jane = make_researcher("jane", display_name="Jane Zhang", openalex="A123")
    jane.groups = ["round-one"]
    ada = make_researcher("ada", display_name="Ada Lovelace", openalex="A456")
    researchers.upsert(jane)
    researchers.upsert(ada)
    researchers.save()

    papers = PaperStore(settings.papers_path)
    papers.upsert(make_paper("Structured Prediction at Scale", year=2025, doi="10.1/a", tracked_for=["jane"]))
    papers.upsert(make_paper("Older Work On Graphs", year=2019, doi="10.1/b", tracked_for=["jane"]))
    papers.upsert(make_paper("Notes On The Analytical Engine", year=2024, doi="10.1/c", tracked_for=["ada"]))
    papers.save()

    return PullServices(
        settings=settings,
        http=None,  # type: ignore[arg-type]
        papers=papers,
        researchers=researchers,
        state=StateStore(settings.state_path),
        adapters={
            SourceName.OPENALEX: FakeAdapter(
                SourceName.OPENALEX, {"A123": [record("w9", "A Brand New Result", doi="10.1/new")]}
            )
        },
    )


def ctx(services, *, confirm=None) -> ToolContext:
    return ToolContext(services=services, confirm=confirm or (lambda name, args: True))


# --------------------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------------------


class TestSchemas:
    def test_every_declared_tool_has_a_handler(self):
        from tracker.chat.tools import _HANDLERS

        assert TOOL_NAMES == set(_HANDLERS)

    def test_mutating_tools_all_exist(self):
        assert MUTATING <= TOOL_NAMES

    def test_the_surface_is_only_list_maintenance_and_activity(self):
        """Coverage and run history are commands, not tools: what the agent cannot reach,
        it cannot get wrong."""
        assert TOOL_NAMES == {
            # the list
            "list_researchers", "show_researcher", "search_people", "add_researcher",
            "import_list", "update_researcher", "set_status", "remove_researcher", "pull",
            "list_quarantine", "resolve_quarantine",
            # the activity
            "search_papers", "recent_papers", "brief",
        }

    def test_schemas_are_well_formed(self):
        for tool in TOOLS:
            schema = tool["input_schema"]
            assert tool["description"].strip()
            assert schema["type"] == "object"
            assert set(schema.get("required", [])) <= set(schema["properties"])

    def test_an_unknown_tool_is_an_error_not_a_crash(self, services):
        assert "error" in execute("delete_everything", {}, ctx(services))


# --------------------------------------------------------------------------------------
# Read tools
# --------------------------------------------------------------------------------------


class TestReadTools:
    def test_list_researchers(self, services):
        result = execute("list_researchers", {}, ctx(services))
        assert result["count"] == 2
        assert {r["researcher_id"] for r in result["researchers"]} == {"jane", "ada"}

    def test_list_researchers_by_group(self, services):
        result = execute("list_researchers", {"group": "round-one"}, ctx(services))
        assert [r["researcher_id"] for r in result["researchers"]] == ["jane"]

    def test_a_group_nobody_is_in_says_which_groups_exist(self, services):
        """Models invent 'all' as a group name; an empty list would look like an empty store."""
        result = execute("list_researchers", {"group": "all"}, ctx(services))
        assert result["refused"] is True
        assert result["known_groups"] == ["round-one"]

    def test_show_researcher_includes_the_resolution_trail(self, services):
        result = execute("show_researcher", {"researcher_id": "jane"}, ctx(services))
        assert result["paper_count"] == 2
        assert result["resolution"]["method"]
        assert len(result["recent_papers"]) == 2

    def test_show_researcher_that_does_not_exist(self, services):
        assert "no researcher" in execute("show_researcher", {"researcher_id": "nobody"}, ctx(services))["error"]

    def test_search_papers_by_text_and_year(self, services):
        result = execute("search_papers", {"text": "structured prediction"}, ctx(services))
        assert result["matched"] == 1
        assert result["papers"][0]["title"] == "Structured Prediction at Scale"

        assert execute("search_papers", {"year_from": 2024}, ctx(services))["matched"] == 2

    def test_search_papers_by_researcher(self, services):
        assert execute("search_papers", {"researcher_id": "ada"}, ctx(services))["matched"] == 1

    def test_results_are_bounded(self, services):
        from tracker.chat.tools import MAX_ROWS

        for index in range(60):
            services.papers.upsert(make_paper(f"Filler Paper Number {index}", doi=f"10.9/{index}", tracked_for=["jane"]))
        result = execute("search_papers", {"limit": 500}, ctx(services))
        assert result["showing"] == MAX_ROWS
        assert result["matched"] > MAX_ROWS

    def test_brief_scopes_to_one_researcher_and_one_period(self, services):
        result = execute("brief", {"researcher_id": "jane", "year": 2025}, ctx(services))
        assert result["papers_in_window"] == 1
        assert result["papers_tracked_overall"] == 2
        assert result["window"] == {"start": "2025-01-01", "end": "2025-12-31"}
        assert result["by_work_type"] == {"journal-article": 1}
        assert result["last_pull"] == {"jane": None}

    def test_brief_reads_a_relative_window(self, services):
        result = execute("brief", {"group": "round-one", "since": "2y"}, ctx(services))
        assert result["scope"] == "group:round-one"
        assert result["window"]["start"] and result["window"]["end"] is None

    def test_brief_until_a_bare_year_covers_that_whole_year(self, services):
        result = execute("brief", {"researcher_id": "jane", "until": "2019"}, ctx(services))
        assert [paper["title"] for paper in result["papers"]] == ["Older Work On Graphs"]

    def test_brief_on_a_mistyped_id_is_an_error_not_an_empty_answer(self, services):
        assert "no researcher" in execute("brief", {"researcher_id": "jame"}, ctx(services))["error"]

    def test_list_quarantine(self, settings, services):
        paper = make_paper("A Held Record", doi="10.1/held", tracked_for=["jane"])
        paper.flags = [Flag(code=FlagCode.WEAK_ATTRIBUTION, severity=FlagSeverity.WARN, detail="name-only match")]
        append_jsonl(
            settings.quarantine_path,
            [QuarantineRecord(paper=paper, reason="verification unavailable", researcher_ids=["jane"], quarantined_at=NOW)],
        )
        result = execute("list_quarantine", {}, ctx(services))
        assert result["count"] == 1
        assert "weak_attribution" in result["records"][0]["flags"][0]


# --------------------------------------------------------------------------------------
# Mutating tools
# --------------------------------------------------------------------------------------


class TestMutatingTools:
    def test_a_declined_action_changes_nothing(self, services):
        result = execute("set_status", {"researcher_id": "jane", "paused": True}, ctx(services, confirm=lambda n, a: False))
        assert result["cancelled"] is True
        assert str(services.researchers.get("jane").status) == "active"

    def test_pause_and_resume(self, services):
        execute("set_status", {"researcher_id": "jane", "paused": True}, ctx(services))
        assert str(services.researchers.get("jane").status) == "paused"
        execute("set_status", {"researcher_id": "jane", "paused": False}, ctx(services))
        assert str(services.researchers.get("jane").status) == "active"

    def test_removing_can_keep_or_drop_the_papers(self, services):
        result = execute("remove_researcher", {"researcher_id": "ada", "drop_papers": True}, ctx(services))
        assert result["papers_dropped"] == 1
        assert services.researchers.get("ada") is None

    def test_update_researcher_states_an_id_and_says_what_changed(self, services):
        result = execute(
            "update_researcher",
            {"researcher_id": "jane", "set_ids": {"kitopen": "p3037.105"}, "add_groups": ["ess"]},
            ctx(services),
        )
        assert result["changed"] is True
        assert result["ids"]["kitopen"] == "p3037.105"
        assert result["groups"] == ["ess", "round-one"]
        assert result["next_step"], "gaining an id changes what the next pull can reach"

    def test_update_researcher_is_asked_for_before_it_writes(self, services):
        result = execute(
            "update_researcher",
            {"researcher_id": "jane", "add_groups": ["ess"]},
            ctx(services, confirm=lambda name, args: False),
        )
        assert result["cancelled"] is True
        assert services.researchers.get("jane").groups == ["round-one"]

    def test_update_researcher_rejects_an_id_field_it_does_not_know(self, services):
        result = execute("update_researcher", {"researcher_id": "jane", "set_ids": {"scopus": "7"}}, ctx(services))
        assert "unknown id field" in result["error"]

    def test_pull_runs_the_workflow_and_reports_the_run(self, services):
        result = execute("pull", {"researcher_ids": ["jane"]}, ctx(services))
        assert result["run_id"]
        assert result["summary"]["new"] == 1
        assert services.papers.by_doi("10.1/new") is not None

    def test_dry_run_writes_nothing(self, settings, services):
        before = len(PaperStore.load(settings.papers_path))
        result = execute("pull", {"researcher_ids": ["jane"], "dry_run": True}, ctx(services))
        assert result["dry_run"] is True
        assert len(PaperStore.load(settings.papers_path)) == before

    def test_pull_with_no_targets_explains_itself(self, services):
        execute("set_status", {"researcher_id": "jane", "paused": True}, ctx(services))
        result = execute("pull", {"group": "round-one"}, ctx(services))
        assert "nobody to pull for" in result["error"], "the group exists; everyone in it is paused"

    def test_resolve_quarantine_accepts_into_the_store(self, settings, services):
        paper = make_paper("A Held Record", doi="10.1/held", tracked_for=["jane"])
        append_jsonl(
            settings.quarantine_path,
            [QuarantineRecord(paper=paper, reason="verification unavailable", researcher_ids=["jane"], quarantined_at=NOW)],
        )
        result = execute("resolve_quarantine", {"paper_id": paper.paper_id, "action": "accept"}, ctx(services))
        assert result["action"] == "accepted"
        stored = PaperStore.load(settings.papers_path).get(paper.paper_id)
        assert stored.verification.status is VerificationStatus.HUMAN_OK
        assert stored.verification.checked_by == "human"
        assert execute("list_quarantine", {}, ctx(services))["count"] == 0


# --------------------------------------------------------------------------------------
# The informed system prompt
# --------------------------------------------------------------------------------------


class TestContext:
    def test_the_snapshot_states_what_is_tracked(self, services, settings):
        text = snapshot(services, settings)
        assert "Tracked researchers: 2" in text
        assert "Jane Zhang [jane]" in text
        assert "round-one" in text

    def test_the_snapshot_warns_when_verification_is_unavailable(self, services, settings):
        assert "flagged records will go to quarantine" in snapshot(services, settings)

    def test_the_prompt_forbids_answering_without_a_tool(self, services, settings):
        prompt = build_system_prompt(services, settings)
        assert "never state a paper, a person, an id or a count you have not read from one" in prompt

    def test_the_prompt_tells_the_model_to_ask_rather_than_guess(self, services, settings):
        prompt = build_system_prompt(services, settings)
        assert "Ask rather than guess" in prompt
        # The specific failure mode: retrying a refused id with a near-miss.
        assert "do not \ntry `jane-zhang`" in prompt or "do not try `jane-zhang`" in prompt.replace("\n", " ")


# --------------------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------------------


class TestAgentLoop:
    def agent(self, services, settings, *responses, confirm=None) -> ChatAgent:
        return ChatAgent(
            services=services,
            settings=settings,
            client=StubLLM(*responses),
            confirm=confirm or (lambda name, args: True),
        )

    def test_a_plain_answer_needs_no_tools(self, services, settings):
        agent = self.agent(services, settings, says("Two researchers are tracked."))
        events = list(agent.send("who is tracked?"))
        assert [event.kind for event in events] == ["text"]
        assert "Two researchers" in events[0].text

    def test_a_tool_call_is_executed_and_the_result_fed_back(self, services, settings):
        agent = self.agent(
            services,
            settings,
            calls_tool("list_researchers", {}),
            says("Jane Zhang and Ada Lovelace."),
        )
        events = list(agent.send("who is tracked?"))
        kinds = [event.kind for event in events]
        assert kinds == ["tool_call", "tool_result", "text"]

        result_event = events[1]
        assert result_event.payload["count"] == 2
        # The transcript now carries the tool result, which is what the answer rests on.
        assert [result.name for message in agent.messages for result in message.tool_results] == ["list_researchers"]

    def test_several_tools_in_one_turn(self, services, settings):
        response = Completion(
            tool_calls=[
                ToolCall(id="a", name="list_researchers", arguments={}),
                ToolCall(id="b", name="search_papers", arguments={"year_from": 2024}),
            ]
        )
        agent = self.agent(services, settings, response, says("done"))
        names = [event.name for event in agent.send("summarise") if event.kind == "tool_call"]
        assert names == ["list_researchers", "search_papers"]

    def test_a_declined_mutation_is_reported_back_to_the_model(self, services, settings):
        agent = self.agent(
            services,
            settings,
            calls_tool("set_status", {"researcher_id": "jane", "paused": True}),
            says("Understood, I left it alone."),
            confirm=lambda name, args: False,
        )
        results = [event for event in agent.send("pause jane") if event.kind == "tool_result"]
        assert results[0].payload["cancelled"] is True
        assert str(services.researchers.get("jane").status) == "active"

    def test_a_failing_tool_does_not_end_the_turn(self, services, settings):
        agent = self.agent(
            services,
            settings,
            calls_tool("show_researcher", {"researcher_id": "ghost"}),
            says("There is nobody with that id."),
        )
        events = list(agent.send("show ghost"))
        assert "error" in events[1].payload
        assert events[-1].kind == "text"

    def test_the_loop_is_bounded(self, services, settings):
        from tracker.chat.agent import MAX_TOOL_ROUNDS

        responses = [calls_tool("list_researchers", {}, call_id=f"t{i}") for i in range(MAX_TOOL_ROUNDS + 2)]
        agent = self.agent(services, settings, *responses)
        events = list(agent.send("loop forever"))
        assert events[-1].kind == "notice"
        assert "Stopped after" in events[-1].text

    def test_the_context_is_refreshed_after_a_write(self, services, settings):
        agent = self.agent(
            services,
            settings,
            calls_tool("set_status", {"researcher_id": "jane", "paused": True}),
            says("Paused."),
        )
        list(agent.send("pause jane"))
        assert "1 paused" in agent.system_prompt

    def test_a_whole_turn_runs_over_the_openai_driver(self, services, settings):
        """The chat, the tools and the OpenAI adapter, end to end with a faked SDK."""
        from tracker.llm import OpenAIClient

        from test_llm import FakeOpenAI, openai_response

        fake = FakeOpenAI(
            openai_response(tool_calls=[("call_1", "brief", '{"researcher_id": "jane", "year": 2025}')]),
            openai_response("One paper in 2025: Structured Prediction at Scale."),
        )
        agent = ChatAgent(
            services=services,
            settings=settings,
            client=OpenAIClient(api_key="sk-oai", model="gpt-5.6-terra", client=fake),
        )
        events = list(agent.send("what did Jane publish in 2025?"))

        assert [event.kind for event in events] == ["tool_call", "tool_result", "text"]
        assert events[1].payload["papers_in_window"] == 1
        # The second request carries the tool result the answer rests on, addressed to
        # the call the model made in the first.
        last_item = fake.requests[1]["input"][-1]
        assert last_item["type"] == "function_call_output"
        assert last_item["call_id"] == "call_1"
        assert "Structured Prediction at Scale" in last_item["output"]

    def test_no_api_key_is_a_clear_failure(self, services, settings):
        with pytest.raises(ChatUnavailable, match="no model key found"):
            ChatAgent(services=services, settings=settings)

    def test_a_transport_failure_surfaces_as_unavailable(self, services, settings):
        agent = self.agent(services, settings, ChatUnavailable("connection reset"))
        with pytest.raises(ChatUnavailable, match="connection reset"):
            list(agent.send("hello"))


class TestProgress:
    """A pull takes minutes; silence for minutes is indistinguishable from a hang."""

    def test_notices_reach_a_live_sink_as_they_happen(self, services, settings):
        seen: list[str] = []
        agent = ChatAgent(
            services=services,
            settings=settings,
            client=StubLLM(calls_tool("pull", {"researcher_ids": ["jane"]}), says("done")),
            on_notice=seen.append,
        )
        events = list(agent.send("pull for jane"))

        assert any("pulling for 1 researcher" in line for line in seen)
        # ... and are not replayed as events, which would print each line twice.
        assert [event.kind for event in events if event.kind == "notice"] == []

    def test_without_a_sink_the_notices_still_arrive_as_events(self, services, settings):
        agent = ChatAgent(
            services=services,
            settings=settings,
            client=StubLLM(calls_tool("pull", {"researcher_ids": ["jane"]}), says("done")),
        )
        notices = [event.text for event in agent.send("pull for jane") if event.kind == "notice"]
        assert any("pulling for 1 researcher" in line for line in notices)
