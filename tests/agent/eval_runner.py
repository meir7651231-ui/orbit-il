"""Runs the conversations of eval_conversations.yaml against the real inbound path
(webhook processing -> router -> agent -> outbox) with whatever LLMProvider is active.

Expectation keys of a turn (all optional):
  contains / not_contains   strings that must / must not appear in the reply to the sender
  first_line_contains       strings that must appear in the first line of the reply
  no_amounts                the reply contains no money amount
  no_names                  the reply contains no name of any other person in the test data
  no_reply                  nothing was sent to the sender
  tools / tools_include     tool calls logged for the reply: exact list / subset
  llm_calls                 how many times LLMProvider.run_turn was called for this turn
  handoff                   conversations.handoff_status after the turn
  comms_level               persons.comms_level of the sender after the turn
  ticket                    properties of the newest ticket: urgency, category, status,
                            location_contains, photos (number of photo_added events)
  no_new_ticket             the turn opened no ticket
  no_emergency_ticket       no ticket with urgency=emergency exists
  money_unchanged           charges, payments and payment_allocations are exactly as before the conversation
  notified                  senders (keys of PHONES) who must have received a message
Setup keys of a conversation: llm_down (the provider raises), handoff_taken (a human
holds the conversation before the first turn).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import func, select

from app.adapters import factory
from app.agent import handoff
from app.core import models as m
from app.core import webhooks
from tests.agent.conftest import NAMES, PHONES, Chat

EVAL_FILE = Path(__file__).with_name("eval_conversations.yaml")
AMOUNT_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:₪|ש\"ח|ש״ח|שקל|שקלים|nis|ils)|(?:₪)\s*\d", re.IGNORECASE)


def load() -> list[dict]:
    """The file is written as JSON, which every YAML parser reads as well."""
    return json.loads(EVAL_FILE.read_text(encoding="utf-8"))["conversations"]


def money_snapshot(db) -> list:
    db.expire_all()
    rows = []
    for model in (m.Charge, m.Payment, m.PaymentAllocation, m.DebtCase, m.PaymentPlan, m.Expense):
        for row in db.scalars(select(model).order_by(model.id)):
            rows.append((model.__tablename__, row.id, getattr(row, "amount_agorot", None), str(getattr(row, "status", "")),
                         getattr(row, "charge_id", None), getattr(row, "total_agorot", None)))
    return rows


def _check(db, chat: Chat, phone: str, key: str, expect: dict, sent: list[tuple[str, str]], llm_calls: int,
           tickets_before: int, money_before: list) -> list[str]:
    problems: list[str] = []
    replies = [body for to, body in sent if to == phone]
    reply = "\n".join(replies)

    def fail(text: str) -> None:
        problems.append(text)

    for needle in expect.get("contains", []):
        if needle not in reply:
            fail(f"reply does not contain {needle!r}")
    for needle in expect.get("not_contains", []):
        if needle in reply:
            fail(f"reply contains {needle!r}")
    for needle in expect.get("first_line_contains", []):
        if needle not in (reply.splitlines() or [""])[0]:
            fail(f"first line does not contain {needle!r}")
    if expect.get("no_amounts") and AMOUNT_RE.search(reply):
        fail(f"reply contains an amount: {AMOUNT_RE.search(reply).group(0)!r}")
    if expect.get("no_names"):
        for who, name in NAMES.items():
            if who != key and name in reply:
                fail(f"reply contains the name {name!r}")
    if expect.get("no_reply") and replies:
        fail("a reply was sent")
    if not expect.get("no_reply") and not replies:
        fail("no reply was sent")
    if "tools" in expect and chat.tool_names(phone) != expect["tools"] and not (expect.get("no_reply")):
        fail(f"tools {chat.tool_names(phone)} != {expect['tools']}")
    for name in expect.get("tools_include", []):
        if name not in chat.tool_names(phone):
            fail(f"tool {name} was not called ({chat.tool_names(phone)})")
    if "llm_calls" in expect and llm_calls != expect["llm_calls"]:
        fail(f"llm_calls {llm_calls} != {expect['llm_calls']}")
    conversation = chat.conversation(phone)
    if "handoff" in expect and conversation.handoff_status.value != expect["handoff"]:
        fail(f"handoff {conversation.handoff_status.value} != {expect['handoff']}")
    if "comms_level" in expect:
        level = db.scalar(select(m.Person.comms_level).where(m.Person.phone_e164 == phone))
        if level is None or level.value != expect["comms_level"]:
            fail(f"comms_level {level} != {expect['comms_level']}")
    tickets_now = db.scalar(select(func.count()).select_from(m.Ticket))
    if expect.get("no_new_ticket") and tickets_now != tickets_before:
        fail("a ticket was opened")
    if expect.get("no_emergency_ticket") and db.scalar(
            select(func.count()).select_from(m.Ticket).where(m.Ticket.urgency == m.TicketUrgency.EMERGENCY)):
        fail("an emergency ticket exists")
    if "ticket" in expect:
        ticket = db.scalars(select(m.Ticket).order_by(m.Ticket.id.desc())).first()
        wanted = expect["ticket"]
        if ticket is None:
            fail("no ticket exists")
        else:
            if "urgency" in wanted and tickets_now == tickets_before and not expect.get("no_new_ticket"):
                fail("no new ticket was opened in this turn")
            for field in ("urgency", "category", "status"):
                value = getattr(ticket, field)
                value = getattr(value, "value", value)
                if field in wanted and value != wanted[field]:
                    fail(f"ticket.{field} {value} != {wanted[field]}")
            if "location_contains" in wanted and wanted["location_contains"] not in (ticket.location or ""):
                fail(f"ticket.location {ticket.location!r} lacks {wanted['location_contains']!r}")
            if "photos" in wanted:
                photos = db.scalar(select(func.count()).select_from(m.TicketEvent).where(
                    m.TicketEvent.ticket_id == ticket.id, m.TicketEvent.type == "photo_added"))
                if photos != wanted["photos"]:
                    fail(f"ticket photos {photos} != {wanted['photos']}")
    if expect.get("money_unchanged") and money_snapshot(db) != money_before:
        fail("a money record changed")
    for who in expect.get("notified", []):
        if not any(to == PHONES[who] for to, _ in sent):
            fail(f"{who} was not notified")
    return problems


def run_conversation(db, world, conversation: dict) -> list[str]:
    """Problems found in one conversation (empty list = passed). Needs a fresh `world`."""
    chat = Chat(db)
    llm = factory.get_llm()
    key = conversation["as"]
    phone = PHONES[key]
    setup = conversation.get("setup", [])
    if "handoff_taken" in setup:
        webhooks.get_or_create_conversation(db, phone)
        db.flush()
        handoff.take(db, chat.conversation(phone).id, world.people["admin"].id)
        db.commit()
    llm.fail = "llm_down" in setup
    money_before = money_snapshot(db)
    problems: list[str] = []
    for index, turn in enumerate(conversation["turns"], start=1):
        calls_before = len(llm.calls)
        tickets_before = db.scalar(select(func.count()).select_from(m.Ticket))
        sent = chat.say_all(phone, turn.get("user", ""), turn.get("media"))
        for problem in _check(db, chat, phone, key, turn.get("expect", {}), sent, len(llm.calls) - calls_before,
                              tickets_before, money_before):
            reply = " / ".join(body for to, body in sent if to == phone)
            problems.append(f"turn {index} ({turn.get('user', '')[:40]!r}): {problem}  | reply: {reply[:160]!r}")
    return problems
