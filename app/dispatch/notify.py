"""Outgoing messages of the dispatch package. Everything goes through app.core.messaging
(the outbox), so the sending window, the "הסר" rule and the `essential` flag of package 4
keep working. Four audiences:

  vendors     operational messages about work they were asked to do: always essential.
              An emergency call is sent with emergency=True (any hour, Shabbat included);
              a quote request or a reminder waits for the sending window like any
              proactive message.
  reporters   updates about a ticket (templates ticket_update, vendor_visit_confirmation,
              satisfaction_check). Not essential: a resident who wrote "הסר" was promised
              billing and emergency messages only, so these are suppressed for them.
              Emergency updates ("who is on the way") are sent with emergency=True.
  committee   templates named committee_*: essential by name (app.core.messaging).
  owner       app.agent.handoff.alert_owner (template owner_alert, essential).

Every template carries params["text"], the complete Hebrew message (what the mock shows),
next to the named parameters of the Meta template (app/agent/templates/whatsapp_templates.json).

A message to a reporter that is produced while that reporter's own inbound message is
still being handled (the emergency handler runs before the agent's first reply is sent,
and a vendor may accept in the same instant) must not overtake that reply. Inside
`after_reply()` such a message is not queued at all: it is kept on the ticket as a
`notice_pending` event and sent by flush_pending(), which the every-minute job
emergency_escalation_watch calls first. So the resident reads "call 102 / close the main
valve" first and "X is on the way" within the minute after it.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import handoff
from app.billing import common
from app.core import messaging
from app.core.config import get_settings
from app.core.models import Outbox, Person, Ticket, TicketEvent, Vendor
from app.core.timeutil import ensure_utc, utcnow
from app.dispatch import tickets

T_QUOTE_REQUEST = "vendor_quote_request"
T_QUOTE_REMINDER = "vendor_quote_reminder"
T_WORK_ORDER = "vendor_work_order"
T_VISIT_REMINDER = "vendor_visit_reminder"
T_COMPLETION_REQUEST = "vendor_completion_request"
T_EMERGENCY_CALL = "vendor_emergency_call"
T_DOCUMENT_EXPIRY = "vendor_document_expiry"
T_TICKET_UPDATE = "ticket_update"
T_VISIT_CONFIRMATION = "vendor_visit_confirmation"
T_SATISFACTION = "satisfaction_check"
T_APPROVAL_REQUEST = "committee_approval_request"
T_EMERGENCY_ALERT = "committee_emergency_alert"
T_COMMITTEE_UPDATE = "committee_ticket_update"

PENDING_MAX_AGE = timedelta(days=1)
_after_reply: ContextVar[bool] = ContextVar("dispatch_after_reply", default=False)


@contextmanager
def after_reply() -> Iterator[None]:
    """Inside this block, messages to reporters are kept on the ticket (`notice_pending`)
    and sent by flush_pending(), so they cannot overtake the agent's reply."""
    token = _after_reply.set(True)
    try:
        yield
    finally:
        _after_reply.reset(token)


def brand() -> str:
    return get_settings().BRAND_NAME


def signature() -> str:
    return f"{brand()}, בשם נציגות הבניין (הודעה אוטומטית)"


def _payload(text: str, params: dict | None) -> dict:
    return {**(params or {}), "brand_name": brand(), "text": text}


def to_vendor(db: Session, vendor: Vendor, template: str, text: str, params: dict | None = None, *,
              building_id: int | None = None, ticket: Ticket | None = None, about: str = "",
              emergency: bool = False) -> Outbox | None:
    """One operational message to a vendor. Recorded on the ticket as `vendor_contact`,
    which is how a later free-text answer of the vendor is matched to the ticket."""
    if not vendor.phone_e164:
        return None
    row = messaging.send_template(db, vendor.phone_e164, template, _payload(text, params), building_id=building_id,
                                  emergency=emergency, essential=True)
    if ticket is not None:
        tickets.add_event(db, ticket, "vendor_contact", {"vendor_id": vendor.id, "about": about or template,
                                                         "outbox_id": row.id})
    return row


def contact_sent_at(db: Session, ticket: Ticket, vendor_id: int, about: str) -> datetime | None:
    """When the latest message of this kind actually left for the vendor (it may have waited
    for the sending window). None: not sent yet. Follow-up timers count from this moment,
    so a vendor is never "silent for 24 hours" about a message that was held over Shabbat."""
    for event in reversed(tickets.events_of(db, ticket.id, "vendor_contact")):
        data = event.data_json or {}
        if data.get("vendor_id") == vendor_id and data.get("about") == about:
            row = db.get(Outbox, data.get("outbox_id")) if data.get("outbox_id") else None
            return ensure_utc(row.sent_at) if row is not None and row.sent_at is not None else None
    return None


def document_to_vendor(db: Session, vendor: Vendor, file_path: str, caption: str, *, building_id: int | None = None,
                       emergency: bool = False) -> Outbox | None:
    if not vendor.phone_e164:
        return None
    return messaging.send_document(db, vendor.phone_e164, file_path, caption, building_id=building_id,
                                   emergency=emergency, essential=True)


def to_person(db: Session, person: Person | None, template: str, text: str, params: dict | None = None, *,
              building_id: int | None = None, emergency: bool = False, essential: bool | None = None) -> Outbox | None:
    if person is None or not person.phone_e164:
        return None
    return messaging.send_template(db, person.phone_e164, template, _payload(text, params), building_id=building_id,
                                   emergency=emergency, essential=essential)


def to_reporters(db: Session, ticket: Ticket, template: str, text_for, params: dict | None = None, *,
                 emergency: bool = False) -> list[Outbox]:
    """Message everyone who reported the ticket. `text_for(person)` builds the text, so
    each gets their own name. Returns the queued rows (suppressed ones included); inside
    after_reply() nothing is queued yet and the list is empty."""
    people = [p for p in tickets.reporters(db, ticket) if p.phone_e164]
    if _after_reply.get():
        if people:
            tickets.add_event(db, ticket, "notice_pending", {
                "template": template, "params": params or {}, "emergency": emergency, "sent": False,
                "texts": {str(person.id): text_for(person) for person in people}})
        return []
    rows = []
    for person in people:
        row = to_person(db, person, template, text_for(person),
                        {**(params or {}), "recipient_name": person.full_name, "ticket_id": ticket.id},
                        building_id=ticket.building_id, emergency=emergency)
        if row is not None:
            rows.append(row)
    return rows


def flush_pending(db: Session, now: datetime | None = None) -> int:
    """Send the reporter messages that were held back by after_reply(). Returns how many."""
    now = ensure_utc(now or utcnow())
    sent = 0
    for event in db.scalars(select(TicketEvent).where(TicketEvent.type == "notice_pending",
                                                      TicketEvent.at >= now - PENDING_MAX_AGE).order_by(TicketEvent.id)):
        data = dict(event.data_json or {})
        if data.get("sent"):
            continue
        ticket = db.get(Ticket, event.ticket_id)
        for person_id, text in (data.get("texts") or {}).items():
            person = db.get(Person, int(person_id))
            row = to_person(db, person, data["template"], text,
                            {**(data.get("params") or {}), "recipient_name": person.full_name if person else "",
                             "ticket_id": ticket.id},
                            building_id=ticket.building_id, emergency=bool(data.get("emergency")))
            sent += row is not None
        event.data_json = {**data, "sent": True}
    db.flush()
    return sent


def committee_people(db: Session, building_id: int) -> list[Person]:
    """Members who may approve; every member when nobody may."""
    return common.committee_people(db, building_id, approvers=True) or common.committee_people(db, building_id)


def to_committee(db: Session, building_id: int, template: str, text_for, params: dict | None = None, *,
                 emergency: bool = False, exclude_phone: str | None = None, people: list[Person] | None = None,
                 file_path: str | None = None, caption: str = "") -> list[Outbox]:
    rows = []
    for person in (people if people is not None else committee_people(db, building_id)):
        if not person.phone_e164 or person.phone_e164 == exclude_phone:
            continue
        row = messaging.send_template(db, person.phone_e164, template,
                                      _payload(text_for(person), {**(params or {}), "recipient_name": person.full_name}),
                                      building_id=building_id, emergency=emergency, essential=True)
        rows.append(row)
        if file_path:
            messaging.send_document(db, person.phone_e164, file_path, caption, building_id=building_id,
                                    emergency=emergency, essential=True)
    return rows


def to_owner(db: Session, kind: str, text: str, *, building_id: int | None = None, emergency: bool = False,
             detail: dict | None = None, dedupe_key: str | None = None) -> int:
    """Alert the company owner (audit_log row + WhatsApp template owner_alert)."""
    return handoff.alert_owner(db, kind, text, building_id=building_id, detail=detail, emergency=emergency,
                               dedupe_key=dedupe_key)
