"""Entry point of package 4: every inbound WhatsApp message arrives here through the
inbound-message hook of app.core.hooks (the module is listed in EXTENSION_MODULES).

Routing, in this order:
  1. who is it?  conversation.identify(): by phone number only.
       resident / committee member   -> steps 2-5
       vendor                        -> events.on_vendor_message handlers (package 5);
                                        until they exist: logged, handed to the owner
       company owner (admin)         -> a short note; the owner works in the dashboard
       unknown number                -> emergency check, then onboarding_flow (no model, no data)
  2. an open emergency waiting for "where / what"      -> the answer is added to the ticket
  3. emergency_detect.detect(text)                      -> emergency ticket + fixed reply, at once
  4. a committee command ("אשר ...", "דחה ...")         -> committee_commands
  4a. events.on_resident_message handlers (package 5)   -> e.g. the answer to "was the fault fixed?"
  5. a human has taken the conversation (handoff=taken) -> logged, no automatic reply
  6. resident_agent.handle_message

Steps 2-3 run before anything else and never involve the model, so an emergency is
handled the same way when the LLM provider is down, when a human holds the conversation
and for a number that is not registered.

The hook runs inside the webhook's transaction. If anything here fails unexpectedly the
work of this message is rolled back to a savepoint, the sender gets the fixed fallback
text, and the owner is alerted; the stored inbound message is kept.
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.adapters.base import InboundMessage
from app.agent import (
    committee_commands,
    events,
    guardrails,
    handoff,
    onboarding_flow,
    resident_agent,
    texts,
    tools,
)
from app.agent import conversation as conv_mod
from app.agent import emergency_detect as ed
from app.core import hooks
from app.core.models import Conversation, CounterpartType, HandoffStatus, Message

log = logging.getLogger(__name__)

_COUNTERPART = {conv_mod.RESIDENT: CounterpartType.RESIDENT, conv_mod.UNKNOWN: CounterpartType.RESIDENT,
                conv_mod.COMMITTEE: CounterpartType.COMMITTEE, conv_mod.ADMIN: CounterpartType.COMMITTEE,
                conv_mod.VENDOR: CounterpartType.VENDOR}


def _sync_conversation(conversation: Conversation, sender: conv_mod.Sender) -> None:
    if sender.person is not None and conversation.person_id != sender.person.id:
        conversation.person_id = sender.person.id
    conversation.counterpart_type = _COUNTERPART[sender.kind]
    if sender.kind in (conv_mod.RESIDENT, conv_mod.COMMITTEE) and sender.building_id is not None:
        conversation.building_id = sender.building_id


def _emergency(ctx: tools.ToolContext) -> tools.ToolOutcome | None:
    match = ed.detect(ctx.text)
    if match is not None:           # a new report, or more about the open one (open_emergency never opens a second ticket)
        return tools.open_emergency(ctx, match, ctx.text, source="keyword")
    return tools.open_emergency_followup(ctx)


def _send_emergency(db: Session, conversation: Conversation, sender: conv_mod.Sender, message: Message,
                    outcome: tools.ToolOutcome) -> None:
    conv_mod.reply(db, conversation, sender.phone, outcome.text, emergency=True,
                   tool_calls=[{"name": "report_emergency", "arguments": {}, "ok": True, "data": outcome.data}])
    conv_mod.log_decision(db, conversation, "agent_reply",
                          {"route": "emergency", "tools": ["report_emergency"], "message_id": message.id,
                           "ticket_id": outcome.data.get("ticket_id")},
                          f"person:{sender.person_id}" if sender.person_id else None)


def _vendor(db: Session, conversation: Conversation, sender: conv_mod.Sender, message: Message,
            inbound: InboundMessage) -> None:
    handled = events.fire(db, events.vendor_message_handlers, sender.vendor, conversation, message, inbound,
                          label="vendor_message")
    if any(handled):
        return
    first = conv_mod.is_new_session(db, conversation)
    handoff.request(db, conversation, sender, reason="vendor_message", summary=inbound.text or "")
    if first:
        conv_mod.reply(db, conversation, sender.phone, texts.VENDOR_ACK)


def _unknown(db: Session, conversation: Conversation, sender: conv_mod.Sender, message: Message,
             inbound: InboundMessage) -> None:
    text = (inbound.text or "").strip()
    ctx = tools.ToolContext(db=db, conversation=conversation, sender=sender, message=message, text=text)
    outcome = _emergency(ctx)
    if outcome is not None:
        _send_emergency(db, conversation, sender, message, outcome)
        return
    route = guardrails.pre_route(db, text, sender) if text else None
    if route is not None and route.kind == guardrails.HUMAN:
        reply = tools.request_human(ctx, topic="other", summary=text, reason="resident_request").text
    elif route is not None and route.kind in (guardrails.COMMS_REMOVE, guardrails.COMMS_JOIN):
        reply = texts.COMMS_UNKNOWN
    else:
        reply = onboarding_flow.handle(db, conversation, sender, text)
    conv_mod.reply(db, conversation, sender.phone, reply)
    conv_mod.log_decision(db, conversation, "agent_reply", {"route": "unknown_sender", "message_id": message.id})


def route(db: Session, message: Message, inbound: InboundMessage) -> None:
    conversation = db.get(Conversation, message.conversation_id)
    phone = conversation.phone_e164
    sender = conv_mod.identify(db, phone)
    _sync_conversation(conversation, sender)
    tools.expire_emergency_state(conversation)
    text = (inbound.text or "").strip()

    if sender.kind == conv_mod.VENDOR:
        _vendor(db, conversation, sender, message, inbound)
        return
    if sender.kind == conv_mod.ADMIN:
        if conv_mod.is_new_session(db, conversation):
            conv_mod.reply(db, conversation, sender.phone, texts.ADMIN_NOTE)
        return
    if sender.kind == conv_mod.UNKNOWN:
        _unknown(db, conversation, sender, message, inbound)
        return

    ctx = tools.ToolContext(db=db, conversation=conversation, sender=sender, message=message, text=text)
    outcome = _emergency(ctx)
    if outcome is not None:
        _send_emergency(db, conversation, sender, message, outcome)
        return
    if sender.committee_building_ids:
        answer = committee_commands.try_handle(db, sender, text)
        if answer is not None:
            conv_mod.reply(db, conversation, sender.phone, answer)
            conv_mod.log_decision(db, conversation, "agent_reply", {"route": "committee_command", "message_id": message.id},
                                  f"person:{sender.person_id}")
            return
    # ADDITION (package 5): a registered handler may take a resident's message before the model does,
    # e.g. the answer to "was the fault fixed?" (plan 4.4 step 9). It answers by itself.
    if any(events.fire(db, events.resident_message_handlers, sender, conversation, message, inbound,
                       label="resident_message")):
        conv_mod.log_decision(db, conversation, "agent_reply", {"route": "dispatch", "message_id": message.id},
                              f"person:{sender.person_id}")
        return
    if conversation.handoff_status == HandoffStatus.TAKEN:
        conv_mod.log_decision(db, conversation, "message_for_human", {"message_id": message.id},
                              f"person:{sender.person_id}")
        return
    resident_agent.handle_message(db, conversation, sender, message, inbound)


@hooks.on_inbound_message
def handle_inbound(db: Session, message: Message, inbound: InboundMessage) -> None:
    """Registered with app.core.hooks; called once per new inbound message."""
    try:
        with db.begin_nested():
            route(db, message, inbound)
    except Exception as exc:  # noqa: BLE001 - never let a bug lose the message or leave the sender unanswered
        log.exception("agent failed on message %s", message.id)
        conversation = db.get(Conversation, message.conversation_id)
        handoff.alert_owner(db, "agent_error",
                            f"תקלה פנימית בסוכן הוואטסאפ ({type(exc).__name__}). ההודעה נשמרה, והפונה קיבל הודעת גיבוי.",
                            building_id=conversation.building_id,
                            detail={"conversation_id": conversation.id, "message_id": message.id, "error": str(exc)[:500]})
        if conversation.phone_e164:
            conv_mod.reply(db, conversation, conversation.phone_e164, texts.llm_down(handoff.owner_phone(db)))
