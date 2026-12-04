"""AnthropicLLM: the real LLMProvider, on Claude through the official `anthropic` SDK
(plan 5.2, "הנחיות LLM למימוש האמיתי"; spec in docs/wp4-handoff.md). Loaded only with
PROVIDER_MODE=live. Everything about the request follows the plan and the SDK guide:

    model             settings.LLM_MODEL (claude-opus-5-5)
    thinking          {"type": "adaptive"} (this model cannot run without thinking)
    output_config     {"effort": ...} chosen PER TOOL SET, because run_turn() carries no effort:
                        "low"     resident conversations (the default)
                        "medium"  reading a vendor's quote (the tool record_vendor_reply)
    system            one text block with cache_control: the prompt and the tool definitions
                      are byte-identical in every call, so they are served from the prompt cache
    tools             passed as they are (strict: true is already on every definition);
                      no tool_choice (only "auto" exists on this model), no prefill
    fallbacks         server-side, "default" (beta server-side-fallback-2026-07-01): a request the
                      safety classifiers decline by mistake is retried by Anthropic on another model
    stop_reason       checked BEFORE the content is read: "refusal" and "max_tokens" return
                      LLMTurn(text=None, tool_calls=[], confident=False) and no tool runs

Thinking blocks. The interface gives the agent only text and tool calls, and the agent sends
back only those. The API requires the assistant turn of a tool round to come back complete
(thinking blocks unchanged, in place). So this adapter remembers the full content of every
answer that asked for tools, keyed by its tool_use ids, and puts it back into the history
of the next round of the same turn. Nothing is kept across turns: a new inbound message
starts from plain text history.

What `confident` means here (the interface needs it; the model does not return it). The
value is computed from the answer, not asked from the model:

    False   the request was declined or cut off (refusal / max_tokens);
    False   the answer has no text and no tool call;
    False   a text answer given WITHOUT any tool in this turn that admits it did not
            understand or does not know (UNSURE_MARKERS). An answer like that carries no
            data and no action, which is what plan 4.3 step 5 means by "לא בטוחה";
    True    everything else: a tool call (the code checks and executes it), an answer
            that relays a tool result, or a plain, direct reply (a greeting, a clarifying
            question with a purpose).

Two unsure answers in a row open a handoff (app.agent.handoff). The marker list is a
starting point and must be tuned on real conversations during the pilot (runbook).

The key comes from ANTHROPIC_API_KEY; the SDK reads nothing else here and nothing is logged
but the request id, the stop reason and the token counts.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any

from app.adapters.base import LLMTurn, ToolCall
from app.core.config import get_settings

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16_000                     # thinking counts toward it; non-streaming requests stay under the SDK timeout
REQUEST_TIMEOUT_SECONDS = 60.0          # a resident is waiting on WhatsApp
EFFORT_DEFAULT = "low"                  # resident conversations (plan 5.2)
EFFORT_BY_TOOL = {"record_vendor_reply": "medium"}     # reading a quote out of a vendor's free text (plan 5.2)
_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
NO_ANSWER_STOP_REASONS = {"refusal", "max_tokens"}
REMEMBERED_TURNS = 256

# Hebrew (and a little English) phrases by which a text-only answer says "I did not understand /
# I do not know". Compared against the text without punctuation.
UNSURE_MARKERS = (
    "לא הבנתי", "לא הצלחתי להבין", "לא ברור לי", "איני מבין", "אינני מבין", "אני לא מבין", "לא בטוח", "לא בטוחה",
    "איני בטוח", "אינני בטוח", "איני יודע", "אינני יודע", "אני לא יודע", "אין לי מידע", "אין לי אפשרות לדעת",
    "אין ביכולתי", "לא אוכל לענות", "אפשר לנסח שוב", "תוכל לנסח שוב", "תוכלי לנסח שוב", "אפשר להסביר שוב",
    "i'm not sure", "i am not sure", "i don't know", "i do not understand", "i didn't understand",
)


def choose_effort(tools: list[dict]) -> str:
    """The highest effort any offered tool asks for; EFFORT_DEFAULT when none does."""
    best = EFFORT_DEFAULT
    for tool in tools or []:
        wanted = EFFORT_BY_TOOL.get(str(tool.get("name")))
        if wanted and _EFFORT_ORDER.index(wanted) > _EFFORT_ORDER.index(best):
            best = wanted
    return best


def _plain(text: str) -> str:
    return " ".join("".join(ch if ch.isalnum() or ch in "' " else " " for ch in text.lower()).split())


def looks_unsure(text: str) -> bool:
    plain = f" {_plain(text)} "
    return any(f" {_plain(marker)} " in plain for marker in UNSURE_MARKERS)


def _used_tools_this_turn(history: list[dict]) -> bool:
    """True when the history ends with tool results: the answer relays data of a tool."""
    if not history:
        return False
    content = history[-1].get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _block_dict(block: Any) -> dict:
    if isinstance(block, dict):
        return block
    for method in ("to_dict", "model_dump"):
        fn = getattr(block, method, None)
        if callable(fn):
            return fn(exclude_none=True) if method == "model_dump" else fn()
    raise TypeError(f"cannot serialise content block {type(block).__name__}")


class AnthropicLLM:
    def __init__(self, client: Any | None = None) -> None:
        if client is None:
            import anthropic  # the official SDK; imported lazily (live mode only)

            settings = get_settings()
            if not settings.ANTHROPIC_API_KEY:
                raise RuntimeError("ANTHROPIC_API_KEY is required in PROVIDER_MODE=live")
            client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=REQUEST_TIMEOUT_SECONDS)
        self.client = client
        self._turns: OrderedDict[tuple[str, ...], list[dict]] = OrderedDict()     # tool_use ids -> full assistant content

    # -- history -------------------------------------------------------------------------
    def _restore(self, history: list[dict]) -> list[dict]:
        """Put back the complete assistant content (thinking blocks included) of the tool
        rounds of this turn; everything else passes through untouched."""
        out = []
        for message in history:
            content = message.get("content")
            if message.get("role") == "assistant" and isinstance(content, list):
                ids = tuple(b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
                full = self._turns.get(ids) if ids else None
                if full is not None:
                    message = {"role": "assistant", "content": full}
            out.append(message)
        return out

    def _remember(self, calls: list[ToolCall], content: list[dict]) -> None:
        self._turns[tuple(call.id for call in calls)] = content
        while len(self._turns) > REMEMBERED_TURNS:
            self._turns.popitem(last=False)

    # -- the call ------------------------------------------------------------------------
    def run_turn(self, system: str, history: list[dict], tools: list[dict]) -> LLMTurn:
        settings = get_settings()
        request: dict[str, Any] = {
            "model": settings.LLM_MODEL,
            "max_tokens": MAX_TOKENS,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": choose_effort(tools)},
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": self._restore(history),
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
        }
        if tools:
            request["tools"] = tools
        response = self.client.beta.messages.create(**request)

        usage = getattr(response, "usage", None)
        log.info("llm turn: request=%s model=%s stop=%s in=%s cached=%s out=%s effort=%s",
                 getattr(response, "_request_id", None), getattr(response, "model", None), response.stop_reason,
                 getattr(usage, "input_tokens", None), getattr(usage, "cache_read_input_tokens", None),
                 getattr(usage, "output_tokens", None), request["output_config"]["effort"])

        # stop_reason first: a declined or truncated answer may hold partial content that must not be used
        if response.stop_reason in NO_ANSWER_STOP_REASONS:
            details = getattr(response, "stop_details", None)
            log.warning("llm turn without an answer: stop_reason=%s category=%s", response.stop_reason,
                        getattr(details, "category", None))
            return LLMTurn(text=None, tool_calls=[], confident=False)

        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            kind = getattr(block, "type", None)
            if kind == "text" and getattr(block, "text", ""):
                texts.append(block.text)
            elif kind == "tool_use":
                arguments = block.input if isinstance(block.input, dict) else {}
                calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(arguments)))
        text = "\n".join(t.strip() for t in texts if t.strip()) or None
        if calls:
            self._remember(calls, [_block_dict(block) for block in response.content])
            return LLMTurn(text=text, tool_calls=calls, confident=True)
        if text is None:
            return LLMTurn(text=None, tool_calls=[], confident=False)
        confident = _used_tools_this_turn(history) or not looks_unsure(text)
        return LLMTurn(text=text, tool_calls=[], confident=confident)
