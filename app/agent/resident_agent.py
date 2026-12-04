"""The resident agent: one inbound message in, one reply out (plan 4.3 step 3).

Order of work for a message from a registered resident or committee member:
  1. media only (photo with no text, voice note)        fixed handling, no model
  2. guardrails.pre_route                                fixed routes, no model
  3. the model loop over LLMProvider.run_turn, with the tools of app/agent/tools.py
  4. guardrails.check_reply on what the model wrote
  5. conversation.reply: identification line, send, log in `messages`
Emergencies are caught before this module is called (router), and again inside the
tools if the model tries to file one as an ordinary ticket.

The system prompt is static (prompts/resident_system.md + prompts/style_guide.md with
the brand name filled in). It contains no resident data: everything about the person
reaches the model through tool results only.

If the provider raises, the resident gets the fixed fallback text with the owner's phone
number, the conversation is handed to a human and the owner is alerted (obstacle 20).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.base import InboundMessage
from app.agent import conversation as conv_mod
from app.agent import guardrails, handoff, texts, tools
from app.core.config import get_settings
from app.core.models import Conversation, Message, MessageDirection
from app.core.timeutil import to_local, utcnow

log = logging.getLogger(__name__)
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
SEPARATOR = "\n---\n"


@dataclass
class TurnResult:
    route: str                                   # "llm", a guardrails route, "media", "voice", "empty", "llm_failure"
    reply: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    llm_called: bool = False
    confident: bool = True
    violations: list[str] = field(default_factory=list)
    handoff: bool = False
    emergency: bool = False


# ----------------------------------------------------------------------------
# System prompt
# ----------------------------------------------------------------------------
@lru_cache
def _prompt_body(name: str) -> str:
    text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
    return text.split(SEPARATOR, 1)[1].strip() if SEPARATOR in text else text.strip()


def compose_system_prompt() -> str:
    """The full system prompt sent to the model. Identical for every resident and every
    building, so it is cached by the provider and can never leak account data."""
    body = _prompt_body("resident_system.md") + "\n\n" + _prompt_body("style_guide.md")
    return body.replace("{{brand_name}}", get_settings().BRAND_NAME)


# ----------------------------------------------------------------------------
# The turn
# ----------------------------------------------------------------------------
def _log_call(name: str, arguments: dict, outcome: tools.ToolOutcome) -> dict:
    return {"name": name, "arguments": arguments, "ok": outcome.ok, "data": outcome.data}


def _fixed_route(ctx: tools.ToolContext, route: guardrails.Route) -> tuple[str, list[dict], bool]:
    """Reply text, logged tool calls and whether a handoff was opened, for a fixed route."""
    db, conversation, text = ctx.db, ctx.conversation, ctx.text
    conv_mod.log_decision(db, conversation, f"route_{route.kind}", {"matched": route.matched},
                          f"person:{ctx.person_id}" if ctx.person_id else None)
    if route.kind == guardrails.HUMAN:
        outcome = tools.request_human(ctx, topic="other", summary=text, reason="resident_request")
        return outcome.text, [_log_call("request_human", {"topic": "other"}, outcome)], True
    if route.kind in (guardrails.COMMS_REMOVE, guardrails.COMMS_JOIN):
        level = "essential_only" if route.kind == guardrails.COMMS_REMOVE else "all"
        outcome = tools.set_comms_level(ctx, level=level)
        return outcome.text, [_log_call("set_comms_level", {"level": level}, outcome)], False
    if route.kind == guardrails.ABUSE:
        outcome = tools.request_human(ctx, topic="abuse", summary=text, reason="abuse", prefix=texts.ABUSE_NOTE)
        return outcome.text, [_log_call("request_human", {"topic": "abuse"}, outcome)], True
    if route.kind == guardrails.PRIVACY:
        return texts.PRIVACY_REFUSAL, [], False
    if route.kind == guardrails.INJECTION:
        return texts.INJECTION_REFUSAL, [], False
    if route.kind == guardrails.MONEY_CHANGE:
        outcome = tools.request_human(ctx, topic="discount_or_plan", summary=text, reason="tool", prefix=texts.NO_PROMISE)
        return outcome.text, [_log_call("request_human", {"topic": "discount_or_plan"}, outcome)], True
    outcome = tools.request_human(ctx, topic="legal", summary=text, reason="tool", prefix=texts.NO_LEGAL)
    return outcome.text, [_log_call("request_human", {"topic": "legal"}, outcome)], True


def _blocked_text(ctx: tools.ToolContext, violations: list[str]) -> tuple[str, bool]:
    """What is sent instead of a blocked reply that relays no tool text."""
    if "promise" in violations:
        outcome = tools.request_human(ctx, topic="discount_or_plan", summary=ctx.text, reason="guardrail",
                                      prefix=texts.NO_PROMISE)
        return outcome.text, True
    if "legal" in violations:
        outcome = tools.request_human(ctx, topic="legal", summary=ctx.text, reason="guardrail", prefix=texts.NO_LEGAL)
        return outcome.text, True
    if "privacy" in violations:
        return texts.PRIVACY_REFUSAL, False
    if "money" in violations or "status" in violations:
        return texts.MONEY_GUARD, False
    if "eta" in violations:
        return texts.ETA_GUARD, False
    return texts.FALLBACK_NOT_UNDERSTOOD, False


def _llm_failure(ctx: tools.ToolContext, exc: Exception) -> TurnResult:
    db = ctx.db
    log.error("LLM provider failed: %s: %s", type(exc).__name__, exc)
    handoff.request(db, ctx.conversation, ctx.sender, reason="llm_failure", summary=ctx.text, notify=False)
    hour = to_local(utcnow()).strftime("%Y-%m-%dT%H")
    handoff.alert_owner(db, "llm_failure",
                        "המענה האוטומטי (LLM) אינו זמין. דיירים מקבלים הודעת גיבוי קבועה, והפניות ממתינות בתור לטיפול אנושי.",
                        building_id=ctx.conversation.building_id, dedupe_key=f"llm_failure:{hour}",
                        detail={"conversation_id": ctx.conversation.id, "error": f"{type(exc).__name__}: {exc}"[:300]})
    return TurnResult(route="llm_failure", reply=texts.llm_down(handoff.owner_phone(db)), llm_called=True,
                      confident=False, handoff=True)


def _run_model(ctx: tools.ToolContext) -> TurnResult:
    db, conversation, sender = ctx.db, ctx.conversation, ctx.sender
    settings = get_settings()
    system = compose_system_prompt()
    offered = tools.tools_for(sender)
    history = conv_mod.build_history(db, conversation, ctx.message)
    facts = guardrails.Facts()
    outcomes: list[tools.ToolOutcome] = []
    calls: list[dict] = []
    confident = True
    final_text = ""
    try:
        llm = factory.get_llm()
        for _ in range(settings.AGENT_MAX_TOOL_ROUNDS):
            turn = llm.run_turn(system, history, offered)
            confident = confident and bool(turn.confident)
            if not turn.tool_calls:
                final_text = (turn.text or "").strip()
                break
            assistant_blocks: list[dict] = [{"type": "text", "text": turn.text}] if turn.text else []
            result_blocks: list[dict] = []
            for call in turn.tool_calls:
                arguments = call.arguments if isinstance(call.arguments, dict) else {}
                outcome = tools.execute(ctx, call.name, arguments)
                outcomes.append(outcome)
                calls.append(_log_call(call.name, arguments, outcome))
                facts.texts.append(outcome.text)
                facts.names |= outcome.names
                assistant_blocks.append({"type": "tool_use", "id": call.id, "name": call.name, "input": arguments})
                result_blocks.append({"type": "tool_result", "tool_use_id": call.id, "content": outcome.text})
            history = history + [{"role": "assistant", "content": assistant_blocks},
                                 {"role": "user", "content": result_blocks}]
            if any(o.emergency for o in outcomes):
                break
    except Exception as exc:  # noqa: BLE001 - any provider failure gets the fixed fallback
        if any(o.emergency for o in outcomes):
            log.exception("LLM failed after an emergency was recorded; the emergency reply is sent")
        else:
            failure = _llm_failure(ctx, exc)
            failure.tool_calls = calls
            return failure

    result = TurnResult(route="llm", tool_calls=calls, llm_called=True)
    emergency = [o for o in outcomes if o.emergency]
    if emergency:
        result.reply, result.emergency = emergency[-1].text, True
        return result
    result.handoff = any(o.data.get("handoff") for o in outcomes)

    tool_texts = [o.text for o in outcomes if o.text]
    verdict = guardrails.check_reply(db, final_text, facts, ctx.text, sender)
    if not final_text and not tool_texts:
        result.reply, result.confident = texts.FALLBACK_NOT_UNDERSTOOD, False
    elif verdict.ok and final_text:
        # what the tools returned always reaches the resident word for word, even when the
        # model left it out or rephrased it
        missing = [text for text in dict.fromkeys(tool_texts) if text not in final_text]
        result.reply = "\n\n".join([final_text] + missing)
        result.confident = confident
    else:
        if not verdict.ok:
            result.violations = verdict.violations
            conv_mod.log_decision(db, conversation, "guardrail_blocked",
                                  {"violations": verdict.violations, "detail": verdict.detail,
                                   "blocked_text": guardrails.strip_tool_texts(final_text, facts)[:500]})
        if tool_texts:
            result.reply = "\n\n".join(dict.fromkeys(tool_texts))     # the deterministic texts alone
            result.confident = verdict.ok and confident
        else:
            result.reply, opened = _blocked_text(ctx, verdict.violations)
            result.handoff = result.handoff or opened
            result.confident = False
    return result


def _over_message_limit(db: Session, conversation: Conversation) -> bool:
    """More than AGENT_MAX_MESSAGES_PER_HOUR inbound messages in this conversation in the last hour."""
    limit = get_settings().AGENT_MAX_MESSAGES_PER_HOUR
    if limit <= 0:
        return False
    since = utcnow() - timedelta(hours=1)
    count = db.scalar(select(func.count()).select_from(Message).where(
        Message.conversation_id == conversation.id, Message.direction == MessageDirection.IN, Message.sent_at >= since))
    return (count or 0) > limit


def handle_message(db: Session, conversation: Conversation, sender: conv_mod.Sender, message: Message,
                   inbound: InboundMessage) -> TurnResult:
    """Answer one inbound message of a registered resident or committee member."""
    text = (inbound.text or "").strip()
    ctx = tools.ToolContext(db=db, conversation=conversation, sender=sender, message=message, text=text)
    kind = conv_mod.media_kind(inbound.media_path)

    if kind == "audio" and not text:
        result = TurnResult(route="voice", reply=texts.VOICE_NOT_SUPPORTED)
    elif kind in ("image", "file") and not text:
        ticket = tools.recent_ticket(ctx)
        if ticket is not None:
            tools.attach_photos(ctx, ticket, [inbound.media_path])
            result = TurnResult(route="media", reply=texts.photo_attached(ticket.id),
                                tool_calls=[{"name": "add_to_ticket", "arguments": {"ticket_id": ticket.id}, "ok": True,
                                             "data": {"ticket_id": ticket.id, "photos": 1}}])
        else:
            conv_mod.remember_media(conversation, inbound.media_path)
            result = TurnResult(route="media", reply=texts.MEDIA_NEEDS_TEXT)
    elif not text:
        result = TurnResult(route="empty", reply=texts.EMPTY_MESSAGE)
    else:
        route = guardrails.pre_route(db, text, sender)
        if route is not None:
            reply, calls, opened = _fixed_route(ctx, route)
            result = TurnResult(route=route.kind, reply=reply, tool_calls=calls, handoff=opened)
        elif _over_message_limit(db, conversation):
            # package 8 (security review): one phone number cannot run up the model's bill. The emergency
            # check and the fixed routes ran before this point and are never limited.
            opened = handoff.request(db, conversation, sender, reason="rate_limit", summary=text)
            result = TurnResult(route="rate_limit", reply=texts.TOO_MANY_MESSAGES.format(sla=texts.handoff_sla()),
                                confident=False, handoff=not opened.get("already_open", False))
        else:
            result = _run_model(ctx)

    if result.route == "llm" and not result.emergency:
        if result.confident:
            handoff.note_confident(conversation)
        elif not result.handoff and handoff.note_unsure(db, conversation, sender, text):
            result.handoff = True
            result.reply = f"{result.reply}\n\n{texts.HANDOFF_AFTER_UNSURE.format(sla=texts.handoff_sla())}"
    elif result.route not in ("llm_failure",):
        handoff.note_confident(conversation)

    conv_mod.reply(db, conversation, sender.phone, result.reply, emergency=result.emergency,
                   tool_calls=result.tool_calls)
    conv_mod.log_decision(db, conversation, "agent_reply",
                          {"route": result.route, "tools": [c["name"] for c in result.tool_calls],
                           "confident": result.confident, "violations": result.violations, "handoff": result.handoff,
                           "message_id": message.id},
                          f"person:{sender.person_id}" if sender.person_id else None)
    return result
