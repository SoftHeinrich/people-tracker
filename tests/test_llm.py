"""The model layer: which provider drives, and what each adapter puts on the wire.

OpenAI is the driver here — `OAI_KEY` is what the shells around this tool export — so
these tests pin both the selection rule and the request the OpenAI adapter builds from
our Anthropic-shaped tool declarations. No network: the SDK objects are faked.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tracker.config import load_settings
from tracker.llm import (
    AnthropicClient,
    LLMUnavailable,
    Message,
    OpenAIClient,
    ToolCall,
    ToolResult,
    build_client,
    describe,
    has_key,
    model_for,
    resolve_provider,
)

TOOL = {
    "name": "list_researchers",
    "description": "List tracked researchers.",
    "input_schema": {"type": "object", "properties": {"group": {"type": "string"}}, "required": []},
}


@pytest.fixture
def env(settings, monkeypatch):
    """Settings built fresh after the test has set the variables it cares about."""

    def configure(**variables: str):
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        return load_settings()

    return configure


# --------------------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------------------


class TestProviderSelection:
    def test_oai_key_alone_drives(self, env):
        settings = env(OAI_KEY="sk-oai")
        assert settings.openai_api_key == "sk-oai"
        assert resolve_provider(settings) == "openai"

    def test_openai_wins_when_both_keys_are_present(self, env):
        settings = env(OAI_KEY="sk-oai", ANTHROPIC_API_KEY="sk-ant")
        assert resolve_provider(settings) == "openai"

    def test_anthropic_is_used_when_it_is_the_only_key(self, env):
        assert resolve_provider(env(ANTHROPIC_API_KEY="sk-ant")) == "anthropic"

    def test_an_explicit_provider_overrides_the_default(self, env):
        settings = env(OAI_KEY="sk-oai", ANTHROPIC_API_KEY="sk-ant", TRACKER_LLM_PROVIDER="anthropic")
        assert resolve_provider(settings) == "anthropic"
        assert build_client(settings, client=object()).provider == "anthropic"

    def test_no_key_names_both_variables(self, settings):
        with pytest.raises(LLMUnavailable, match="OPENAI_API_KEY / OAI_KEY"):
            resolve_provider(settings)
        assert has_key(settings) is False
        assert describe(settings) == "(no model key)"

    def test_the_model_defaults_to_the_best_one_for_the_provider(self, env):
        assert model_for(env(OAI_KEY="sk-oai")) == "gpt-5.6-terra"

    def test_the_anthropic_default_applies_when_it_drives(self, env):
        assert model_for(env(ANTHROPIC_API_KEY="sk-ant", TRACKER_LLM_PROVIDER="anthropic")) == "claude-sonnet-5"

    def test_an_explicit_model_is_used_as_given(self, env):
        assert describe(env(OAI_KEY="sk-oai", TRACKER_MODEL="gpt-4.1")) == "openai/gpt-4.1"

    def test_the_flex_tier_is_carried_into_the_request(self, env):
        fake = FakeOpenAI(openai_response("ok"))
        build_client(env(OAI_KEY="sk-oai"), client=fake).complete(system="", messages=[])
        assert fake.requests[0]["service_tier"] == "flex"

    def test_an_empty_tier_lets_the_account_default_stand(self, env):
        fake = FakeOpenAI(openai_response("ok"))
        build_client(env(OAI_KEY="sk-oai", TRACKER_OPENAI_SERVICE_TIER=""), client=fake).complete(
            system="", messages=[]
        )
        assert "service_tier" not in fake.requests[0]

    def test_a_configured_provider_without_its_key_is_unavailable(self, env):
        settings = env(ANTHROPIC_API_KEY="sk-ant", TRACKER_LLM_PROVIDER="openai")
        assert has_key(settings) is False
        with pytest.raises(LLMUnavailable, match="OPENAI_API_KEY / OAI_KEY is not set"):
            build_client(settings)


# --------------------------------------------------------------------------------------
# OpenAI adapter
# --------------------------------------------------------------------------------------


class FakeOpenAI:
    """`client.responses.create`, recording every request it was given."""

    def __init__(self, *canned, error: Exception | None = None) -> None:
        self.requests: list[dict] = []
        self._canned = list(canned)
        self._error = error
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        if self._error is not None:
            raise self._error
        if not self._canned:
            raise AssertionError("fake OpenAI client ran out of responses")
        return self._canned.pop(0)


def openai_response(text: str | None = None, tool_calls=None) -> SimpleNamespace:
    """The Responses API's output list: reasoning, message and function_call items."""
    output = [SimpleNamespace(type="reasoning", summary=[])]
    if text is not None:
        output.append(
            SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text)])
        )
    output.extend(
        SimpleNamespace(type="function_call", id=f"fc_{call_id}", call_id=call_id, name=name, arguments=arguments)
        for call_id, name, arguments in (tool_calls or [])
    )
    return SimpleNamespace(output=output, status="completed", service_tier="flex")


class TestOpenAIAdapter:
    def client(self, fake: FakeOpenAI, model: str = "gpt-5") -> OpenAIClient:
        return OpenAIClient(api_key="sk-oai", model=model, client=fake)

    def test_tools_are_flattened_from_our_anthropic_shape(self):
        fake = FakeOpenAI(openai_response("hello"))
        self.client(fake).complete(system="be brief", messages=[Message(role="user", text="hi")], tools=[TOOL])

        request = fake.requests[0]
        assert request["tools"] == [
            {
                "type": "function",
                "name": "list_researchers",
                "description": "List tracked researchers.",
                "parameters": TOOL["input_schema"],
            }
        ]
        assert request["tool_choice"] == "auto"
        assert request["instructions"] == "be brief", "the system prompt is not an input item here"
        assert request["input"] == [{"role": "user", "content": "hi"}]

    def test_a_forced_tool_is_named_the_way_the_responses_api_wants_it(self):
        fake = FakeOpenAI(openai_response(tool_calls=[("call_1", "list_researchers", "{}")]))
        completion = self.client(fake).complete(
            system="", messages=[Message(role="user", text="who")], tools=[TOOL], force_tool="list_researchers"
        )
        assert fake.requests[0]["tool_choice"] == {"type": "function", "name": "list_researchers"}
        assert completion.tool_calls == [ToolCall(id="call_1", name="list_researchers", arguments={})]

    def test_reasoning_items_are_skipped_and_text_is_collected(self):
        fake = FakeOpenAI(openai_response("two researchers"))
        completion = self.client(fake).complete(system="", messages=[])
        assert completion.text == "two researchers"
        assert completion.tool_calls == []

    def test_tool_arguments_arrive_as_a_dict(self):
        fake = FakeOpenAI(openai_response(tool_calls=[("call_1", "brief", json.dumps({"researcher_id": "jane"}))]))
        completion = self.client(fake).complete(system="", messages=[], tools=[TOOL])
        assert completion.tool_calls[0].arguments == {"researcher_id": "jane"}

    def test_unparseable_arguments_are_an_empty_call_not_a_crash(self):
        fake = FakeOpenAI(openai_response(tool_calls=[("call_1", "brief", "{not json")]))
        completion = self.client(fake).complete(system="", messages=[], tools=[TOOL])
        assert completion.tool_calls[0].arguments == {}

    def test_a_transcript_with_tool_results_round_trips(self):
        fake = FakeOpenAI(openai_response("two researchers"))
        transcript = [
            Message(role="user", text="who is tracked?"),
            Message(role="assistant", text="checking", tool_calls=[ToolCall(id="call_1", name="list_researchers", arguments={"group": "kikit"})]),
            Message(role="tool", tool_results=[ToolResult(id="call_1", name="list_researchers", content='{"count": 2}')]),
        ]
        completion = self.client(fake).complete(system="s", messages=transcript, tools=[TOOL])

        rendered = fake.requests[0]["input"]
        # A call and its result are separate items, addressed to each other by call_id.
        assert [item.get("type", item.get("role")) for item in rendered] == [
            "user",
            "assistant",
            "function_call",
            "function_call_output",
        ]
        assert rendered[2]["arguments"] == '{"group": "kikit"}'
        assert rendered[3] == {"type": "function_call_output", "call_id": "call_1", "output": '{"count": 2}'}
        assert completion.text == "two researchers"

    def test_the_output_cap_is_sent_as_max_output_tokens(self):
        fake = FakeOpenAI(openai_response("ok"))
        self.client(fake).complete(system="", messages=[], max_tokens=64)
        assert fake.requests[0]["max_output_tokens"] == 64

    def test_a_provider_failure_is_normalized_and_keeps_its_class(self):
        class AuthenticationError(RuntimeError):
            pass

        fake = FakeOpenAI(error=AuthenticationError("bad key"))
        with pytest.raises(LLMUnavailable) as caught:
            self.client(fake).complete(system="", messages=[])
        assert caught.value.cause == "AuthenticationError"
        assert "bad key" in str(caught.value)


# --------------------------------------------------------------------------------------
# Anthropic adapter
# --------------------------------------------------------------------------------------


class TestAnthropicAdapter:
    def test_blocks_are_rendered_and_parsed(self):
        response = SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="checking"),
                SimpleNamespace(type="tool_use", id="tu_1", name="brief", input={"year": 2025}),
            ]
        )
        requests: list[dict] = []
        fake = SimpleNamespace(
            messages=SimpleNamespace(create=lambda **kwargs: (requests.append(kwargs), response)[1])
        )
        client = AnthropicClient(api_key="sk-ant", model="claude-sonnet-5", client=fake)

        completion = client.complete(
            system="s",
            messages=[
                Message(role="user", text="what about 2025?"),
                Message(role="assistant", tool_calls=[ToolCall(id="tu_1", name="brief", arguments={"year": 2025})]),
                Message(role="tool", tool_results=[ToolResult(id="tu_1", name="brief", content="{}")]),
            ],
            tools=[TOOL],
            force_tool="brief",
        )

        assert requests[0]["tool_choice"] == {"type": "tool", "name": "brief"}
        assert requests[0]["tools"] == [TOOL], "Anthropic takes our declarations as they are"
        assert requests[0]["messages"][-1]["content"][0]["type"] == "tool_result"
        assert completion.text == "checking"
        assert completion.tool_calls == [ToolCall(id="tu_1", name="brief", arguments={"year": 2025})]
