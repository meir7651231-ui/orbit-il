"""AnthropicLLM: the request it builds (plan 5.2), what it does with each stop reason, the
thinking blocks it puts back, the meaning of `confident`, and the effort it picks per tool.
The official SDK is used for real; only its HTTP transport is replaced by fixture answers."""
from __future__ import annotations

import json

import anthropic
import httpx2
import pytest

from app.adapters import factory
from app.adapters.anthropic_llm import AnthropicLLM, choose_effort, looks_unsure
from app.agent import tools as agent_tools
from app.dispatch import vendor_agent

from .conftest import LIVE_ENV, fixture

SYSTEM = "אתה העוזר האוטומטי של ועד הבית. ענה בעברית פשוטה."


def make(*answers: str) -> tuple[AnthropicLLM, list[httpx2.Request]]:
    queue, seen = list(answers), []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        data = fixture(queue.pop(0) if len(queue) > 1 else queue[0])
        return httpx2.Response(data["status"], json=data["json"], headers={"request-id": "req_fixture"})

    client = anthropic.Anthropic(api_key=LIVE_ENV["ANTHROPIC_API_KEY"], max_retries=0,
                                 http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))
    return AnthropicLLM(client), seen


def body(request: httpx2.Request) -> dict:
    return json.loads(request.content)


def test_request_follows_the_plan(live_env):
    llm, seen = make("anthropic/text_plain.json")
    offered = agent_tools.TOOL_DEFINITIONS
    llm.run_turn(SYSTEM, [{"role": "user", "content": "שלום"}], offered)
    [request] = seen
    sent = body(request)
    assert request.url.path == "/v1/messages"
    assert LIVE_ENV["ANTHROPIC_API_KEY"] in (request.headers.get("x-api-key"), request.headers.get("authorization", "")[7:])
    assert sent["model"] == "claude-opus-5-5"
    assert sent["thinking"] == {"type": "adaptive"}
    assert sent["output_config"] == {"effort": "low"}, "resident conversations run at low effort"
    assert sent["system"] == [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}], "prompt caching"
    assert sent["tools"] == offered and all(tool["strict"] is True for tool in sent["tools"])
    assert "tool_choice" not in sent, "only `auto` exists on this model: never forced"
    assert sent["messages"] == [{"role": "user", "content": "שלום"}], "no prefill: the last message is the user's"
    assert sent["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    assert sent["max_tokens"] >= 8_000
    for forbidden in ("temperature", "top_p", "top_k", "budget_tokens"):
        assert forbidden not in json.dumps(sent)


def test_effort_is_chosen_by_the_tools_offered(live_env):
    assert choose_effort(agent_tools.TOOL_DEFINITIONS) == "low"
    assert choose_effort([vendor_agent.REPLY_TOOL]) == "medium", "reading a vendor's quote (plan 5.2)"
    assert choose_effort([]) == "low" and choose_effort(agent_tools.TOOL_DEFINITIONS + [vendor_agent.REPLY_TOOL]) == "medium"
    llm, seen = make("anthropic/vendor_quote.json")
    turn = llm.run_turn("קרא את הודעת בעל המקצוע.", [{"role": "user", "content": "אלף מאתיים כולל"}], [vendor_agent.REPLY_TOOL])
    assert body(seen[0])["output_config"] == {"effort": "medium"}
    assert turn.tool_calls[0].name == "record_vendor_reply" and turn.tool_calls[0].arguments["amount"] == 1200 and turn.confident


def test_tool_round_replays_the_complete_assistant_turn_with_its_thinking_block(live_env):
    llm, seen = make("anthropic/tool_use.json", "anthropic/text_after_tool.json")
    history = [{"role": "user", "content": "מה היתרה שלי?"}]
    turn = llm.run_turn(SYSTEM, history, agent_tools.TOOL_DEFINITIONS)
    [call] = turn.tool_calls
    assert (call.id, call.name, call.arguments, turn.text) == ("toolu_fixture01", "get_my_balance", {}, None)
    # the agent echoes only the tool_use block (it never saw the thinking block)
    history += [{"role": "assistant", "content": [{"type": "tool_use", "id": call.id, "name": call.name, "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call.id, "content": "היתרה לתשלום: 350.00 ₪"}]}]
    final = llm.run_turn(SYSTEM, history, agent_tools.TOOL_DEFINITIONS)
    second = body(seen[1])["messages"]
    assert second[1] == {"role": "assistant", "content": fixture("anthropic/tool_use.json")["json"]["content"]}, \
        "thinking block first, unchanged, then the tool_use block"
    assert second[0] == history[0] and second[2] == history[2]
    assert body(seen[1])["system"] == body(seen[0])["system"] and body(seen[1])["tools"] == body(seen[0])["tools"], "stable cache prefix"
    assert final.text == "היתרה לתשלום: 350.00 ₪" and final.tool_calls == [] and final.confident is True


@pytest.mark.parametrize("answer", ["anthropic/refusal.json", "anthropic/max_tokens.json"])
def test_declined_or_truncated_answer_gives_no_text_and_no_tool_calls(live_env, answer):
    llm, _ = make(answer)
    turn = llm.run_turn(SYSTEM, [{"role": "user", "content": "מה היתרה שלי?"}], agent_tools.TOOL_DEFINITIONS)
    assert (turn.text, turn.tool_calls, turn.confident) == (None, [], False), "stop_reason is read before the content"


def test_confident_rules(live_env):
    plain, _ = make("anthropic/text_plain.json")
    assert plain.run_turn(SYSTEM, [{"role": "user", "content": "שלום"}], []).confident is True
    unsure, _ = make("anthropic/text_unsure.json")
    turn = unsure.run_turn(SYSTEM, [{"role": "user", "content": "בלה בלה"}], [])
    assert turn.confident is False and turn.text
    # the same words after a tool result relay data of a tool: not "unsure"
    after_tool = [{"role": "user", "content": "?"},
                  {"role": "assistant", "content": [{"type": "tool_use", "id": "t9", "name": "get_my_balance", "input": {}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": "אין נתונים"}]}]
    assert unsure.run_turn(SYSTEM, after_tool, agent_tools.TOOL_DEFINITIONS).confident is True
    assert looks_unsure("סליחה, לא הבנתי. אפשר לנסח שוב?") and looks_unsure("I'm not sure what you mean")
    assert not looks_unsure("באיזו קומה הנזילה?") and not looks_unsure("פתחתי קריאה מספר 12.")


def test_provider_errors_reach_the_agent_as_exceptions(live_env):
    llm, _ = make("anthropic/overloaded.json")
    with pytest.raises(anthropic.APIStatusError):
        llm.run_turn(SYSTEM, [{"role": "user", "content": "שלום"}], [])


def test_factory_builds_the_adapter_in_live_mode_and_needs_the_key(monkeypatch, live_env):
    from app.core.config import reset_settings_cache

    monkeypatch.setenv("PROVIDER_MODE", "live")
    reset_settings_cache()
    factory.reset()
    assert isinstance(factory.get_llm(), AnthropicLLM)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    reset_settings_cache()
    factory.reset()
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        factory.get_llm()


def test_resident_agent_end_to_end_through_the_real_sdk(live_env, db):
    """The whole resident turn with the real adapter in place of MockLLM: the model asks for
    get_my_balance, the code runs the tool, and the resident gets the tool's own text."""
    from app.core import timeutil
    from tests.agent.conftest import MONDAY_NOON, PHONES, Chat, build_world

    llm, seen = make("anthropic/tool_use.json", "anthropic/text_after_tool.json")
    timeutil.set_clock(lambda: MONDAY_NOON)
    build_world(db)
    db.commit()
    factory.override("llm", llm)
    replies = Chat(db).say(PHONES["owner2"], "כמה אני חייב?")
    assert len(seen) == 2 and body(seen[1])["messages"][-1]["content"][0]["type"] == "tool_result"
    assert "350" in "\n".join(replies)
