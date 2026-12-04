"""The tools of the resident agent (plan 4.3) and their definitions for Claude.

Design rules, all enforced here in code:

1. A tool acts for the person the phone number belongs to. No tool takes a person id,
   and a unit number is accepted only when it is one of that person's own units; asking
   about any other unit returns the privacy refusal (plan 2.6, obstacle 12).
2. No tool changes a charge, a payment, a debt case, an expense or an approval. The
   billing calls are the read-mostly functions of app.billing.service (obstacle 7).
3. Every tool returns a finished Hebrew text for the resident, built by app.agent.texts
   from database values. Amounts, dates and payment status therefore come from
   deterministic code; the model relays the text and guardrails.py checks that it did
   not add figures of its own (obstacle 6).
4. A ticket is only recorded here (row in `tickets`, first row in `ticket_events`) and
   announced through app.agent.events. Triage, vendors, quotes and the emergency call
   belong to package 5.

Definitions: TOOL_DEFINITIONS is the list passed to LLMProvider.run_turn and, by the
real adapter, to the Anthropic Messages API as `tools`. Every definition has
`strict: true` and a closed schema (all properties required, optional values are
nullable), because the model in use does not accept a forced tool_choice (plan 5.2).
The descriptions are read from prompts/tool_descriptions.md.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.agent import emergency_detect as ed
from app.agent import events, handoff, texts
from app.billing import service as billing
from app.core import audit, messaging
from app.core.models import (
    Building,
    BuildingVendor,
    CommitteeMember,
    CommsLevel,
    Conversation,
    Message,
    Person,
    RecurringTask,
    Ticket,
    TicketEvent,
    TicketStatus,
    TicketUrgency,
    Vendor,
)
from app.core.phones import format_phone_local
from app.core.timeutil import utcnow

log = logging.getLogger(__name__)
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

TRADES = ["cleaning", "gardening", "elevator", "plumbing", "electric", "locksmith", "other"]
EMERGENCY_KINDS = list(ed.KINDS)
HANDOFF_TOPICS = ["complaint_neighbor", "dispute", "discount_or_plan", "payment_proof", "standing_charge",
                  "special_request", "legal", "other"]
INFO_TOPICS = ["general", "bank_details", "committee", "vendors", "emergency_numbers"]
BILLING_TOOLS = frozenset({"get_my_balance", "get_payment_link", "get_my_receipts"})
EMERGENCY_WINDOW_MINUTES = 30
RECENT_TICKET_MINUTES = 30
_CLOSED = (TicketStatus.CLOSED, TicketStatus.CANCELLED)


# ----------------------------------------------------------------------------
# Context and result
# ----------------------------------------------------------------------------
@dataclass
class ToolContext:
    db: Session
    conversation: Conversation
    sender: conv_mod.Sender
    message: Message | None = None          # the inbound message being answered
    text: str = ""                          # its text

    @property
    def person_id(self) -> int | None:
        return self.sender.person_id


@dataclass
class ToolOutcome:
    text: str                               # finished Hebrew text for the resident
    ok: bool = True
    must_show: bool = False                 # billing data (every tool text is sent verbatim; this marks money)
    names: set[str] = field(default_factory=set)      # personal names this text may contain
    data: dict = field(default_factory=dict)          # for the message log and tests
    emergency: bool = False                 # send with emergency priority


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def _clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _resolve_unit(ctx: ToolContext, unit_number) -> tuple[dict | None, ToolOutcome | None]:
    """The sender's unit to act on, or the text to send instead."""
    units = ctx.sender.units
    if not units or ctx.person_id is None:
        return None, ToolOutcome(texts.NO_UNIT, ok=False)
    wanted = _clean(unit_number)
    if wanted:
        mine = [u for u in units if u["unit_number"].strip() == wanted]
        if len(mine) == 1:
            return mine[0], None
        if not mine:
            audit.record(ctx.db, action="privacy_refusal", entity="conversations", entity_id=ctx.conversation.id,
                         building_id=ctx.conversation.building_id, actor_name=f"person:{ctx.person_id}",
                         after={"asked_unit": wanted[:20], "via": "tool"})
            return None, ToolOutcome(texts.PRIVACY_REFUSAL, ok=False, data={"privacy_refusal": True})
        units = mine                         # the same number in two buildings
    if len(units) == 1:
        return units[0], None
    return None, ToolOutcome(texts.which_unit([u["unit_number"] for u in units]), ok=False, data={"needs_unit": True})


def _building(ctx: ToolContext) -> tuple[Building | None, ToolOutcome | None]:
    building_id = ctx.sender.building_id
    if building_id is None:
        if len(ctx.sender.building_ids) > 1:
            handoff.request(ctx.db, ctx.conversation, ctx.sender, reason="tool", summary=ctx.text,
                            topic="other")
            return None, ToolOutcome(texts.SEVERAL_BUILDINGS, ok=False, data={"handoff": True})
        return None, ToolOutcome(texts.NO_UNIT, ok=False)
    return ctx.db.get(Building, building_id), None


def _media_of(ctx: ToolContext) -> list[str]:
    """Photos to attach: what came with this message and what was sent just before it."""
    paths = conv_mod.take_pending_media(ctx.conversation)
    if ctx.message is not None and ctx.message.media_path and ctx.message.media_path not in paths:
        paths.append(ctx.message.media_path)
    return [p for p in paths if conv_mod.media_kind(p) in ("image", "file")]


def _actor(ctx: ToolContext) -> str:
    return f"person:{ctx.person_id}" if ctx.person_id else "system"


def _add_event(db: Session, ticket: Ticket, actor: str, type_: str, data: dict) -> TicketEvent:
    event = TicketEvent(ticket_id=ticket.id, at=utcnow(), actor=actor, type=type_, data_json=data)
    db.add(event)
    db.flush()
    return event


def own_ticket_ids(db: Session, person_id: int | None) -> set[int]:
    """Tickets the person reported: as the first reporter, or through a ticket event of
    theirs (package 5 adds a `report_added` event when it merges a duplicate report)."""
    if person_id is None:
        return set()
    ids = set(db.scalars(select(Ticket.id).where(Ticket.reporter_person_id == person_id)))
    ids |= set(db.scalars(select(TicketEvent.ticket_id).where(TicketEvent.actor == f"person:{person_id}")))
    return ids


def _own_tickets(ctx: ToolContext, *, only_open: bool) -> list[Ticket]:
    ids = own_ticket_ids(ctx.db, ctx.person_id)
    if not ids:
        return []
    stmt = select(Ticket).where(Ticket.id.in_(ids)).order_by(Ticket.opened_at.desc(), Ticket.id.desc())
    if only_open:
        stmt = stmt.where(Ticket.status.notin_(_CLOSED))
    return list(ctx.db.scalars(stmt))


def remember_ticket(conversation: Conversation, ticket_id: int) -> None:
    conv_mod.set_state(conversation, last_ticket={"id": ticket_id, "at": utcnow().isoformat()})


def recent_ticket(ctx: ToolContext) -> Ticket | None:
    """The ticket this person opened in this conversation a short while ago, if still open."""
    last = conv_mod.get_state(ctx.conversation).get("last_ticket") or {}
    if not last or not conv_mod.within(last.get("at"), RECENT_TICKET_MINUTES):
        return None
    ticket = ctx.db.get(Ticket, last.get("id"))
    if ticket is None or ticket.status in _CLOSED or ticket.id not in own_ticket_ids(ctx.db, ctx.person_id):
        return None
    return ticket


def attach_photos(ctx: ToolContext, ticket: Ticket, paths: list[str]) -> int:
    for path in paths:
        event = _add_event(ctx.db, ticket, _actor(ctx), "photo_added", {"media_path": path})
        events.fire(ctx.db, events.ticket_updated_handlers, ticket, event, label="ticket_updated")
    return len(paths)


# ----------------------------------------------------------------------------
# Billing (read-only)
# ----------------------------------------------------------------------------
def get_my_balance(ctx: ToolContext, unit_number=None) -> ToolOutcome:
    unit, problem = _resolve_unit(ctx, unit_number)
    if problem:
        return problem
    try:
        balance = billing.get_balance(ctx.db, unit["unit_id"], ctx.person_id)
        status = billing.get_payment_status(ctx.db, unit["unit_id"], ctx.person_id)
    except billing.NotAllowed:
        return ToolOutcome(texts.PRIVACY_REFUSAL, ok=False, data={"privacy_refusal": True})
    return ToolOutcome(texts.render_balance(balance, status), must_show=True,
                       data={"unit_id": unit["unit_id"], "balance_agorot": balance["balance_agorot"]})


def get_payment_link(ctx: ToolContext, unit_number=None) -> ToolOutcome:
    unit, problem = _resolve_unit(ctx, unit_number)
    if problem:
        return problem
    try:
        link = billing.get_payment_link(ctx.db, unit["unit_id"], ctx.person_id)
    except billing.NotAllowed:
        return ToolOutcome(texts.PRIVACY_REFUSAL, ok=False, data={"privacy_refusal": True})
    return ToolOutcome(texts.render_payment_link(unit["unit_number"], link), must_show=True,
                       data={"unit_id": unit["unit_id"], "link_id": link.get("link_id"),
                             "amount_agorot": link.get("amount_agorot", 0)})


def get_my_receipts(ctx: ToolContext, unit_number=None, send_copy="none", receipt_number=None) -> ToolOutcome:
    unit, problem = _resolve_unit(ctx, unit_number)
    if problem:
        return problem
    try:
        receipts = billing.get_receipts(ctx.db, unit["unit_id"], ctx.person_id, limit=6)
        sent_number, failed = None, False
        if send_copy in ("latest", "by_number") and receipts:
            if send_copy == "latest" or receipt_number is None:
                wanted = receipts[0]
            else:
                everything = billing.get_receipts(ctx.db, unit["unit_id"], ctx.person_id, limit=1000)
                wanted = next((r for r in everything if r["number"] == receipt_number), None)
            if wanted is None:
                failed = True
            elif billing.send_receipt(ctx.db, wanted["receipt_id"], unit["unit_id"], ctx.person_id):
                sent_number = wanted["number"]
            else:
                failed = True
    except billing.NotAllowed:
        return ToolOutcome(texts.PRIVACY_REFUSAL, ok=False, data={"privacy_refusal": True})
    return ToolOutcome(texts.render_receipts(unit["unit_number"], receipts, sent_number, failed), must_show=True,
                       data={"unit_id": unit["unit_id"], "sent_receipt_number": sent_number})


# ----------------------------------------------------------------------------
# Tickets
# ----------------------------------------------------------------------------
def _default_vendor(db: Session, building_id: int, trade: str | None) -> Vendor | None:
    if not trade:
        return None
    return db.scalars(
        select(Vendor).join(BuildingVendor, BuildingVendor.vendor_id == Vendor.id)
        .where(BuildingVendor.building_id == building_id, BuildingVendor.trade == trade, Vendor.active.is_(True))
        .order_by(BuildingVendor.is_default.desc(), BuildingVendor.id)).first()


def open_ticket(ctx: ToolContext, category="other", urgency="normal", location="", description="",
                inside_private_unit=False) -> ToolOutcome:
    building, problem = _building(ctx)
    if problem:
        return problem
    description, location = _clean(description), _clean(location)
    category = category if category in TRADES else "other"
    # The model cannot open an emergency as an ordinary ticket: the keyword check decides.
    found = ed.detect(f"{description} {location}") or ed.detect(ctx.text)
    if found is not None:
        return open_emergency(ctx, found, description or ctx.text, source="tool")
    if inside_private_unit:
        vendor = _default_vendor(ctx.db, building.id, category if category != "other" else None)
        conv_mod.log_decision(ctx.db, ctx.conversation, "private_unit_fault", {"category": category}, _actor(ctx))
        return ToolOutcome(texts.private_unit_fault(vendor.name if vendor else None, vendor.phone_e164 if vendor else None,
                                                    category), data={"private_unit": True},
                           names={vendor.name} if vendor else set())
    if len(description) < 3:
        return ToolOutcome(texts.ASK_DESCRIPTION, ok=False, data={"needs": "description"})
    if not location:
        return ToolOutcome(texts.ASK_LOCATION, ok=False, data={"needs": "location"})

    media = _media_of(ctx)
    ticket = Ticket(building_id=building.id, reporter_person_id=ctx.person_id, category=category,
                    urgency=TicketUrgency.URGENT if urgency == "urgent" else TicketUrgency.NORMAL,
                    location=location[:300], description=description[:2000], status=TicketStatus.NEW,
                    opened_at=utcnow())
    ctx.db.add(ticket)
    ctx.db.flush()
    info = {"source": "tool", "kind": None, "life_threatening": False, "trade": category if category != "other" else None,
            "text": ctx.text, "conversation_id": ctx.conversation.id, "reporter_person_id": ctx.person_id,
            "verified_reporter": True, "media_paths": media,
            "message_id": ctx.message.id if ctx.message is not None else None}
    _add_event(ctx.db, ticket, _actor(ctx), "opened", info)
    for path in media:
        _add_event(ctx.db, ticket, _actor(ctx), "photo_added", {"media_path": path})
    remember_ticket(ctx.conversation, ticket.id)
    audit.record(ctx.db, action="ticket_opened", entity="tickets", entity_id=ticket.id, building_id=building.id,
                 actor_name=_actor(ctx), after={"category": category, "urgency": ticket.urgency.value,
                                                 "location": ticket.location, "photos": len(media)})
    events.fire(ctx.db, events.ticket_opened_handlers, ticket, info, label="ticket_opened")
    return ToolOutcome(texts.ticket_opened(ticket.id, category, ticket.location, ticket.urgency.value, len(media)),
                       data={"ticket_id": ticket.id, "urgency": ticket.urgency.value, "photos": len(media)})


def _ticket_view(db: Session, ticket: Ticket) -> dict:
    vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
    view = {"id": ticket.id, "category": ticket.category, "location": ticket.location, "status": ticket.status.value,
            "status_he": texts.STATUS_HE.get(ticket.status.value, ticket.status.value), "opened_at": ticket.opened_at,
            "vendor_name": vendor.name if vendor else None, "scheduled_for": ticket.scheduled_for,
            "open": ticket.status not in _CLOSED}
    provider = events.ticket_status_provider()
    if provider is not None:
        try:
            extra = provider(db, ticket.id) or {}
        except Exception:  # noqa: BLE001 - the database view above is always available
            log.exception("ticket status provider failed for ticket %s", ticket.id)
            extra = {}
        for key in ("status_he", "vendor_name", "scheduled_for", "expected_arrival", "expected_arrival_text",
                    "last_update_he"):
            if extra.get(key) is not None:
                view[key] = extra[key]
    return view


def get_ticket_status(ctx: ToolContext, ticket_id=None) -> ToolOutcome:
    if ticket_id:
        mine = own_ticket_ids(ctx.db, ctx.person_id)
        ticket = ctx.db.get(Ticket, int(ticket_id)) if int(ticket_id) in mine else None
        if ticket is None:
            return ToolOutcome(texts.TICKET_NOT_FOUND, ok=False)
        tickets = [ticket]
    else:
        tickets = _own_tickets(ctx, only_open=True)[:3] or _own_tickets(ctx, only_open=False)[:1]
    views = [_ticket_view(ctx.db, t) for t in tickets]
    return ToolOutcome(texts.render_ticket_status(views), names={v["vendor_name"] for v in views if v["vendor_name"]},
                       data={"ticket_ids": [v["id"] for v in views]})


def add_to_ticket(ctx: ToolContext, ticket_id=None, note="") -> ToolOutcome:
    note = _clean(note)
    mine = own_ticket_ids(ctx.db, ctx.person_id)
    if ticket_id:
        ticket = ctx.db.get(Ticket, int(ticket_id)) if int(ticket_id) in mine else None
    else:
        ticket = next(iter(_own_tickets(ctx, only_open=True)), None)
    if ticket is None or ticket.status in _CLOSED:
        return ToolOutcome(texts.TICKET_NOT_FOUND, ok=False)
    media = _media_of(ctx)
    if not note and not media:
        return ToolOutcome(texts.ASK_DESCRIPTION, ok=False, data={"needs": "note"})
    if note:
        event = _add_event(ctx.db, ticket, _actor(ctx), "note_added", {"text": note[:2000]})
        events.fire(ctx.db, events.ticket_updated_handlers, ticket, event, label="ticket_updated")
    attach_photos(ctx, ticket, media)
    remember_ticket(ctx.conversation, ticket.id)
    return ToolOutcome(texts.note_added(ticket.id, bool(media)), data={"ticket_id": ticket.id, "photos": len(media)})


# ----------------------------------------------------------------------------
# Building information
# ----------------------------------------------------------------------------
def get_building_info(ctx: ToolContext, topic="general", trade=None) -> ToolOutcome:
    building, problem = _building(ctx)
    if problem:
        return problem
    db = ctx.db
    if topic == "bank_details":
        return ToolOutcome(texts.render_bank({"bank_name": building.bank_name, "bank_branch": building.bank_branch,
                                              "bank_account": building.bank_account}))
    if topic == "committee":
        rows = db.execute(select(Person.full_name, CommitteeMember.role).join(CommitteeMember, CommitteeMember.person_id == Person.id)
                          .where(CommitteeMember.building_id == building.id).order_by(CommitteeMember.id)).all()
        members = [(name, role.value) for name, role in rows]
        return ToolOutcome(texts.render_committee(members), names={name for name, _ in members})
    if topic == "vendors":
        stmt = (select(BuildingVendor.trade, Vendor.name, Vendor.phone_e164)
                .join(Vendor, Vendor.id == BuildingVendor.vendor_id)
                .where(BuildingVendor.building_id == building.id, Vendor.active.is_(True)).order_by(BuildingVendor.id))
        if trade in TRADES:
            stmt = stmt.where(BuildingVendor.trade == trade)
        vendors = [(t.value, name, phone) for t, name, phone in db.execute(stmt).all()]
        return ToolOutcome(texts.render_vendors(vendors), names={name for _, name, _ in vendors})
    if topic == "emergency_numbers":
        return ToolOutcome(texts.render_emergency_numbers(building.emergency_numbers_json))
    return ToolOutcome(texts.render_building_general(building.name, building.address, building.city,
                                                     building.units_count, building.has_elevator))


def get_schedule(ctx: ToolContext, trade=None) -> ToolOutcome:
    building, problem = _building(ctx)
    if problem:
        return problem
    trade = trade if trade in TRADES else None
    provider = events.schedule_provider()
    items: list[dict] | None = None
    if provider is not None:
        try:
            items = list(provider(ctx.db, building.id, trade) or [])
        except Exception:  # noqa: BLE001 - fall back to the recurring_tasks table
            log.exception("schedule provider failed")
    if items is None:
        stmt = select(RecurringTask).where(RecurringTask.building_id == building.id).order_by(RecurringTask.next_due)
        if trade:
            stmt = stmt.where(RecurringTask.trade == trade)
        items = []
        for task in ctx.db.scalars(stmt):
            vendor = ctx.db.get(Vendor, task.vendor_id) if task.vendor_id else None
            items.append({"title": task.title, "next_due": task.next_due, "vendor_name": vendor.name if vendor else None})
    return ToolOutcome(texts.render_schedule(items), names={i["vendor_name"] for i in items if i.get("vendor_name")})


# ----------------------------------------------------------------------------
# Human, "הסר"
# ----------------------------------------------------------------------------
def request_human(ctx: ToolContext, topic="other", summary="", reason: str = "tool", prefix: str = "") -> ToolOutcome:
    topic = topic if topic in handoff.TOPIC_TARGET else "other"
    record = handoff.request(ctx.db, ctx.conversation, ctx.sender, reason=reason, topic=topic,
                             summary=_clean(summary) or ctx.text)
    if record.get("already_open"):
        text = (prefix.strip() + "\n" if prefix else "") + texts.HANDOFF_ALREADY
    else:
        text = texts.handoff_ack(record["target"], prefix=prefix)
    return ToolOutcome(text, data={"handoff": True, "topic": topic, "target": record["target"]})


def set_comms_level(ctx: ToolContext, level="essential_only") -> ToolOutcome:
    person = ctx.sender.person
    if person is None:
        return ToolOutcome(texts.COMMS_UNKNOWN, ok=False)
    new = CommsLevel.ALL if level == "all" else CommsLevel.ESSENTIAL_ONLY
    before = person.comms_level
    person.comms_level = new
    audit.record(ctx.db, action="comms_level_changed", entity="persons", entity_id=person.id,
                 building_id=ctx.conversation.building_id, actor_name=f"person:{person.id}",
                 before={"comms_level": before.value}, after={"comms_level": new.value})
    return ToolOutcome(texts.COMMS_ALL if new == CommsLevel.ALL else texts.COMMS_ESSENTIAL,
                       data={"comms_level": new.value})


# ----------------------------------------------------------------------------
# Emergency (plan 4.5 steps 1-3; steps 4-8 are package 5)
# ----------------------------------------------------------------------------
def _emergency_building(ctx: ToolContext) -> tuple[int | None, bool]:
    """(building id, verified). A verified resident's building; for an unknown number the
    building it claimed, if the claim matched one (never told to the sender)."""
    if ctx.sender.building_id is not None:
        return ctx.sender.building_id, True
    if len(ctx.sender.building_ids) > 1:
        return ctx.conversation.building_id, True
    claimed = (conv_mod.get_state(ctx.conversation).get("onboarding") or {}).get("building_id")
    return claimed, False


def _fallback_emergency_alert(ctx: ToolContext, ticket: Ticket | None, match: ed.EmergencyMatch, building: Building | None,
                              description: str) -> None:
    """Nobody is registered to dispatch emergencies (package 5 is not installed), or there
    is no building: tell the owner and the committee right away, so a person acts."""
    who = ctx.sender.person.full_name if ctx.sender.person else "מספר לא מוכר"
    where = building.address if building else "בניין לא מזוהה"
    text = (f"דיווח חירום: {ed.KIND_HE[match.kind]}, {where}. מדווח: {who}, {format_phone_local(ctx.sender.phone)}. "
            f"תוכן: {description[:300]}." + (f" קריאה מספר {ticket.id}." if ticket else " לא נפתחה קריאה."))
    handoff.alert_owner(ctx.db, "emergency_alert", text, building_id=building.id if building else None,
                        emergency=True, detail={"ticket_id": ticket.id if ticket else None, "kind": match.kind})
    if building is None:
        return
    from app.billing import common

    for person in common.committee_people(ctx.db, building.id, approvers=True) or common.committee_people(ctx.db, building.id):
        if person.phone_e164 and person.phone_e164 != ctx.sender.phone:
            messaging.send_template(ctx.db, person.phone_e164, "committee_emergency_alert",
                                    {"building_address": building.address, "kind": ed.KIND_HE[match.kind],
                                     "reporter_name": who, "description": description[:300],
                                     "ticket_id": ticket.id if ticket else "", "text": f"{texts.brand()}: {text}"},
                                    building_id=building.id, emergency=True)


def open_emergency(ctx: ToolContext, match: ed.EmergencyMatch, description: str, *, source: str) -> ToolOutcome:
    """Record the emergency and build the first reply: whom to call, the fixed safety
    script, and at most two questions (where, what). Works with no LLM."""
    db, conversation = ctx.db, ctx.conversation
    description = _clean(description) or ctx.text
    state = conv_mod.get_state(conversation)
    current = state.get("emergency") or {}
    if current and conv_mod.within(current.get("at"), EMERGENCY_WINDOW_MINUTES):
        ticket = db.get(Ticket, current.get("ticket_id")) if current.get("ticket_id") else None
        if ticket is not None and ticket.status not in _CLOSED:
            return emergency_detail(ctx, ticket, description, state=current, new_match=match)

    building_id, verified = _emergency_building(ctx)
    building = db.get(Building, building_id) if building_id else None
    media = _media_of(ctx)
    ticket = None
    info = {"source": source, "kind": match.kind, "life_threatening": match.life_threatening, "trade": match.trade,
            "text": ctx.text, "matched": match.matched, "conversation_id": conversation.id,
            "reporter_person_id": ctx.person_id, "reporter_phone": ctx.sender.phone, "verified_reporter": verified,
            "media_paths": media, "message_id": ctx.message.id if ctx.message is not None else None}
    if building is not None:
        ticket = Ticket(building_id=building.id, reporter_person_id=ctx.person_id, category=match.category,
                        urgency=TicketUrgency.EMERGENCY, location=(match.location or "")[:300] or None,
                        description=description[:2000], status=TicketStatus.NEW, opened_at=utcnow())
        db.add(ticket)
        db.flush()
        _add_event(db, ticket, _actor(ctx), "opened", info)
        for path in media:
            _add_event(db, ticket, _actor(ctx), "photo_added", {"media_path": path})
        remember_ticket(conversation, ticket.id)
    audit.record(db, action="emergency_reported", entity="tickets", entity_id=ticket.id if ticket else None,
                 building_id=building.id if building else None, actor_name=_actor(ctx),
                 after={"kind": match.kind, "source": source, "matched": match.matched, "verified_reporter": verified,
                        "conversation_id": conversation.id})
    if ticket is not None and events.emergency_reported_handlers:
        events.fire(db, events.emergency_reported_handlers, ticket, info, label="emergency_reported")
    else:
        _fallback_emergency_alert(ctx, ticket, match, building, description)
    if ticket is None:
        handoff.request(db, conversation, ctx.sender, reason="emergency_unrouted", summary=description, notify=False)

    awaiting = []
    if ticket is not None:
        if not match.location:
            awaiting.append("where")
        if len(description.split()) < 5:
            awaiting.append("what")
    conv_mod.set_state(conversation, emergency={"ticket_id": ticket.id if ticket else None, "kind": match.kind,
                                                "awaiting": awaiting, "at": utcnow().isoformat()})
    numbers = building.emergency_numbers_json if (building is not None and verified) else None
    valve = building.main_water_valve_note if (building is not None and verified) else None
    lines = [texts.emergency_first_lines(match.kind, numbers, valve, ed.detect_language(ctx.text)),
             texts.emergency_opened(ticket.id if ticket else None)]
    if awaiting:
        lines.append(texts.EMERGENCY_ASK_WHERE if awaiting[0] == "where" else texts.EMERGENCY_ASK_WHAT)
    return ToolOutcome("\n".join(lines), emergency=True,
                       data={"ticket_id": ticket.id if ticket else None, "urgency": "emergency", "kind": match.kind,
                             "emergency": True})


def emergency_detail(ctx: ToolContext, ticket: Ticket, text: str, *, state: dict,
                     new_match: ed.EmergencyMatch | None = None) -> ToolOutcome:
    """A further message about an open emergency: an answer to "where" / "what", or more
    information. Added to the same ticket; never opens a second one."""
    db = ctx.db
    awaiting = list(state.get("awaiting") or [])
    media = _media_of(ctx)
    asked = awaiting.pop(0) if awaiting else None
    text = _clean(text)
    if asked == "where" and text:
        ticket.location = (ed.extract_location(text) or text)[:300]
    elif text:
        ticket.description = f"{ticket.description or ''}\n{text}"[:2000]
    if ticket.location is None and new_match is not None and new_match.location:
        ticket.location = new_match.location[:300]
    event = _add_event(db, ticket, _actor(ctx), "detail_added",
                       {"text": text[:2000], "answers": asked, "media_paths": media,
                        "kind": new_match.kind if new_match else None})
    for path in media:
        _add_event(db, ticket, _actor(ctx), "photo_added", {"media_path": path})
    events.fire(db, events.ticket_updated_handlers, ticket, event, label="ticket_updated")
    conv_mod.set_state(ctx.conversation, emergency={**state, "awaiting": awaiting, "at": state.get("at")})
    lines = []
    if new_match is not None and new_match.life_threatening and new_match.kind != state.get("kind"):
        building = db.get(Building, ticket.building_id)
        verified = ctx.sender.is_resident or bool(ctx.sender.committee_building_ids)
        lines.append(texts.emergency_first_lines(new_match.kind, building.emergency_numbers_json if verified else None,
                                                 None, ed.detect_language(ctx.text)))
    if awaiting:
        lines.append(texts.EMERGENCY_STILL_OPEN.format(ticket_id=ticket.id))
        lines.append(texts.EMERGENCY_ASK_WHERE if awaiting[0] == "where" else texts.EMERGENCY_ASK_WHAT)
    else:
        lines.append(texts.EMERGENCY_DETAIL_SAVED)
    return ToolOutcome("\n".join(lines), emergency=True,
                       data={"ticket_id": ticket.id, "urgency": "emergency", "emergency": True, "detail": True})


def open_emergency_followup(ctx: ToolContext) -> ToolOutcome | None:
    """If the conversation has an open emergency that is still waiting for an answer,
    treat this message as the answer."""
    state = conv_mod.get_state(ctx.conversation).get("emergency") or {}
    if not state or not state.get("awaiting") or not conv_mod.within(state.get("at"), EMERGENCY_WINDOW_MINUTES):
        return None
    ticket = ctx.db.get(Ticket, state.get("ticket_id")) if state.get("ticket_id") else None
    if ticket is None or ticket.status in _CLOSED:
        return None
    return emergency_detail(ctx, ticket, ctx.text, state=state)


def report_emergency(ctx: ToolContext, kind="other", location=None, description="") -> ToolOutcome:
    description = _clean(description) or ctx.text
    match = ed.from_kind(kind, f"{description} {_clean(location)}")
    if location and not match.location:
        match.location = _clean(location)
    return open_emergency(ctx, match, description, source="llm")


def expire_emergency_state(conversation: Conversation) -> None:
    state = conv_mod.get_state(conversation).get("emergency")
    if state and not conv_mod.within(state.get("at"), EMERGENCY_WINDOW_MINUTES + int(timedelta(hours=2).total_seconds() // 60)):
        conv_mod.set_state(conversation, emergency=None)


# ----------------------------------------------------------------------------
# Definitions for the model
# ----------------------------------------------------------------------------
def _nullable(type_: str, description: str) -> dict:
    return {"type": [type_, "null"], "description": description}


_UNIT = _nullable("string", "מספר הדירה, רק אם הדייר ציין אותו במפורש ורק כשיש לו יותר מדירה אחת; אחרת null.")

_SCHEMAS: dict[str, dict] = {
    "get_my_balance": {"unit_number": _UNIT},
    "get_payment_link": {"unit_number": _UNIT},
    "get_my_receipts": {
        "unit_number": _UNIT,
        "send_copy": {"type": "string", "enum": ["none", "latest", "by_number"],
                      "description": "none: רק רשימה. latest: לשלוח גם את קובץ הקבלה האחרונה. by_number: לשלוח את הקבלה שמספרה ב-receipt_number."},
        "receipt_number": _nullable("integer", "מספר הקבלה לשליחה כש-send_copy הוא by_number; אחרת null."),
    },
    "open_ticket": {
        "category": {"type": "string", "enum": TRADES,
                     "description": "cleaning ניקיון, gardening גינון, elevator מעלית, plumbing אינסטלציה ומים, electric חשמל ותאורה, locksmith דלתות, מנעולים ואינטרקום, other כל השאר."},
        "urgency": {"type": "string", "enum": ["normal", "urgent"],
                    "description": "urgent רק כשהתקלה מפריעה מאוד לשימוש בבניין או עלולה להחמיר בתוך יום (למשל מעלית מושבתת, נזילה פעילה)."},
        "location": {"type": "string", "description": "המקום בבניין, במילים של הדייר (למשל \"חדר מדרגות, קומה 2\"). מחרוזת ריקה אם הדייר עדיין לא אמר."},
        "description": {"type": "string", "description": "תיאור התקלה במילים של הדייר, בלי תוספות."},
        "inside_private_unit": {"type": "boolean", "description": "true כשהתקלה בתוך הדירה הפרטית ואינה נוגעת לרכוש המשותף."},
    },
    "get_ticket_status": {"ticket_id": _nullable("integer", "מספר הקריאה אם הדייר ציין; אחרת null, ויוחזרו הקריאות הפתוחות שלו.")},
    "add_to_ticket": {
        "ticket_id": _nullable("integer", "מספר הקריאה אם הדייר ציין; אחרת null, והעדכון יצורף לקריאה הפתוחה האחרונה שלו."),
        "note": {"type": "string", "description": "המידע החדש במילים של הדייר. מחרוזת ריקה כשהדייר רק שלח תמונה."},
    },
    "get_building_info": {
        "topic": {"type": "string", "enum": INFO_TOPICS,
                  "description": "general פרטי הבניין, bank_details חשבון הבנק של הבניין, committee חברי הנציגות, vendors בעלי המקצוע של הבניין, emergency_numbers מספרי חירום."},
        "trade": {"type": ["string", "null"], "enum": TRADES + [None],
                  "description": "רק עם topic=vendors, כדי לקבל בעל מקצוע מתחום אחד; אחרת null."},
    },
    "get_schedule": {"trade": {"type": ["string", "null"], "enum": TRADES + [None],
                               "description": "התחום שעליו נשאל הדייר (ניקיון, גינון, מעלית...), או null לכל העבודות התקופתיות."}},
    "request_human": {
        "topic": {"type": "string", "enum": HANDOFF_TOPICS,
                  "description": "complaint_neighbor תלונה על שכן, dispute מחלוקת או סכסוך, discount_or_plan בקשת הנחה/זיכוי/הסדר תשלומים, payment_proof אסמכתה לתשלום שלא נרשם, standing_charge ביטול או שינוי חיוב חודשי קבוע, special_request בקשה חריגה, legal שאלה משפטית, other כל השאר."},
        "summary": {"type": "string", "description": "משפט או שניים שמסכמים לאדם שיטפל מה הדייר מבקש, בלי פרשנות ובלי הבטחות."},
    },
    "set_comms_level": {"level": {"type": "string", "enum": ["essential_only", "all"],
                                  "description": "essential_only: הודעות חובה בלבד (\"הסר\"). all: חזרה לכל הודעות השירות (\"הצטרף\")."}},
    "report_emergency": {
        "kind": {"type": "string", "enum": EMERGENCY_KINDS,
                 "description": "gas ריח גז, fire אש או עשן, elevator_trapped אדם תקוע במעלית, injury פציעה, electrical קצר/ריח שרוף/הפסקת חשמל כללית, flood הצפה או פיצוץ צנרת, sewage ביוב עולה, hazard סכנה בטיחותית מיידית, door_stuck דלת כניסה או שער תקועים, other חירום אחר."},
        "location": _nullable("string", "המקום בבניין אם הדייר אמר; אחרת null. לא לעכב את הדיווח כדי לברר."),
        "description": {"type": "string", "description": "מה הדייר דיווח, במילים שלו."},
    },
}

TOOL_NAMES = list(_SCHEMAS)


def load_descriptions() -> dict[str, str]:
    """Tool descriptions from prompts/tool_descriptions.md: a `## tool_name` heading
    followed by the description text."""
    text = (PROMPTS_DIR / "tool_descriptions.md").read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for block in re.split(r"^## +", text, flags=re.MULTILINE)[1:]:
        name, _, body = block.partition("\n")
        out[name.strip().strip("`")] = body.strip()
    return out


def build_definitions() -> list[dict]:
    descriptions = load_descriptions()
    definitions = []
    for name, properties in _SCHEMAS.items():
        definitions.append({
            "name": name,
            "description": descriptions[name],
            "strict": True,
            "input_schema": {"type": "object", "properties": properties, "required": list(properties),
                             "additionalProperties": False},
        })
    return definitions


TOOL_DEFINITIONS: list[dict] = build_definitions()

_EXECUTORS: dict[str, Callable[..., ToolOutcome]] = {
    "get_my_balance": get_my_balance, "get_payment_link": get_payment_link, "get_my_receipts": get_my_receipts,
    "open_ticket": open_ticket, "get_ticket_status": get_ticket_status, "add_to_ticket": add_to_ticket,
    "get_building_info": get_building_info, "get_schedule": get_schedule, "request_human": request_human,
    "set_comms_level": set_comms_level, "report_emergency": report_emergency,
}


def tools_for(sender: conv_mod.Sender) -> list[dict]:
    """The tools offered to the model for this sender. Only a person the committee has
    registered (a resident or a committee member) gets tools; anyone else gets none, so
    no building data can be reached (acceptance criterion 6)."""
    if sender.kind not in (conv_mod.RESIDENT, conv_mod.COMMITTEE):
        return []
    return TOOL_DEFINITIONS


def execute(ctx: ToolContext, name: str, arguments: dict | None) -> ToolOutcome:
    """Run one tool call from the model. Unknown tools, tools not offered to this sender
    and arguments outside the schema are refused here, whatever the model asked for."""
    offered = {t["name"] for t in tools_for(ctx.sender)}
    if name not in _EXECUTORS or name not in offered:
        conv_mod.log_decision(ctx.db, ctx.conversation, "tool_refused", {"tool": str(name)[:60]}, _actor(ctx))
        return ToolOutcome(texts.FALLBACK_NOT_UNDERSTOOD, ok=False, data={"refused": True})
    allowed = _SCHEMAS[name]
    clean: dict = {}
    for key, value in (arguments or {}).items():
        if key not in allowed:
            continue
        spec = allowed[key]
        if "enum" in spec and value not in spec["enum"]:
            continue
        types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        if value is None and "null" not in types:
            continue
        if "integer" in types and value is not None:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        clean[key] = value
    return _EXECUTORS[name](ctx, **clean)
