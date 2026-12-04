"""The ticket state machine (plan 4.4), the ticket timeline, duplicate merging and the
functions every other module of the package uses to read a ticket.

Statuses and allowed moves (ALLOWED below is the single source of truth):

    new ─► triaged ─► awaiting_quotes ─► awaiting_approval ─► assigned ─► scheduled ─► in_progress
                 │            ▲                  │               │ ▲          │              │
                 └────────────┼──────────────────┴───────────────┘ │          ▼              ▼
                              └── (rejected: new quotes)            └─── done_by_vendor ─► verified ─► closed
    any open status ─► cancelled          any open status ─► escalated

`escalated` means "the company owner must look at this" (plan 4.4 step 12). It does not
stop the work: the status the ticket had before is kept in the `escalated` event
(data["from"]), `stage()` returns it, and from `escalated` a ticket may move to that
status or to anything that status allows. So a vendor who reports "done" on an escalated
ticket moves it to done_by_vendor exactly as before.

`closed` and `cancelled` are final. A ticket closes only from `verified`.

Every change is one `ticket_events` row. Event types written by this package are listed
in docs/wp5-handoff.md.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.models import Building, Person, Ticket, TicketEvent, TicketStatus, TicketUrgency, Vendor
from app.core.timeutil import ensure_utc, utcnow

S = TicketStatus

ALLOWED: dict[TicketStatus, frozenset[TicketStatus]] = {
    S.NEW: frozenset({S.TRIAGED, S.CANCELLED, S.ESCALATED}),
    S.TRIAGED: frozenset({S.AWAITING_QUOTES, S.AWAITING_APPROVAL, S.ASSIGNED, S.CANCELLED, S.ESCALATED}),
    S.AWAITING_QUOTES: frozenset({S.AWAITING_APPROVAL, S.ASSIGNED, S.CANCELLED, S.ESCALATED}),   # assigned: quote within the limit
    S.AWAITING_APPROVAL: frozenset({S.ASSIGNED, S.AWAITING_QUOTES, S.CANCELLED, S.ESCALATED}),
    S.ASSIGNED: frozenset({S.SCHEDULED, S.IN_PROGRESS, S.DONE_BY_VENDOR, S.TRIAGED, S.CANCELLED, S.ESCALATED}),
    S.SCHEDULED: frozenset({S.IN_PROGRESS, S.DONE_BY_VENDOR, S.ASSIGNED, S.TRIAGED, S.CANCELLED, S.ESCALATED}),
    S.IN_PROGRESS: frozenset({S.DONE_BY_VENDOR, S.CANCELLED, S.ESCALATED}),
    S.DONE_BY_VENDOR: frozenset({S.VERIFIED, S.ASSIGNED, S.ESCALATED}),      # assigned = reopened, no payment
    S.VERIFIED: frozenset({S.CLOSED, S.ESCALATED}),
    S.CLOSED: frozenset(),
    S.CANCELLED: frozenset(),
    S.ESCALATED: frozenset(),            # decided per ticket from the stage it was escalated from: see allowed_from()
}
FINAL = (S.CLOSED, S.CANCELLED)
DUPLICATE_WINDOW = timedelta(hours=48)
EMERGENCY_DUPLICATE_WINDOW = timedelta(hours=3)


class TransitionError(ValueError):
    """A move the state machine does not allow. Nothing was written."""


# ----------------------------------------------------------------------------
# Events
# ----------------------------------------------------------------------------
def add_event(db: Session, ticket: Ticket, type_: str, data: dict | None = None, actor: str = "system",
              at: datetime | None = None) -> TicketEvent:
    event = TicketEvent(ticket_id=ticket.id, at=ensure_utc(at) if at else utcnow(), actor=actor, type=type_,
                        data_json=data or {})
    db.add(event)
    db.flush()
    return event


def events_of(db: Session, ticket_id: int, type_: str | None = None) -> list[TicketEvent]:
    stmt = select(TicketEvent).where(TicketEvent.ticket_id == ticket_id).order_by(TicketEvent.id)
    if type_ is not None:
        stmt = stmt.where(TicketEvent.type == type_)
    return list(db.scalars(stmt))


def last_event(db: Session, ticket_id: int, type_: str) -> TicketEvent | None:
    return db.scalars(select(TicketEvent).where(TicketEvent.ticket_id == ticket_id, TicketEvent.type == type_)
                      .order_by(TicketEvent.id.desc())).first()


def has_event(db: Session, ticket_id: int, type_: str) -> bool:
    return last_event(db, ticket_id, type_) is not None


# ----------------------------------------------------------------------------
# State machine
# ----------------------------------------------------------------------------
def stage(db: Session, ticket: Ticket) -> TicketStatus:
    """Where the ticket is in the work flow: its status, or for an escalated ticket the
    status it was escalated from."""
    if ticket.status != S.ESCALATED:
        return ticket.status
    event = last_event(db, ticket.id, "escalated")
    try:
        return TicketStatus((event.data_json or {}).get("from")) if event else S.TRIAGED
    except ValueError:
        return S.TRIAGED


def allowed_from(db: Session, ticket: Ticket) -> frozenset[TicketStatus]:
    if ticket.status != S.ESCALATED:
        return ALLOWED[ticket.status]
    before = stage(db, ticket)
    return (ALLOWED[before] | {before}) - {S.ESCALATED}


def can_transition(db: Session, ticket: Ticket, new: TicketStatus | str) -> bool:
    return TicketStatus(new) in allowed_from(db, ticket)


def transition(db: Session, ticket: Ticket, new: TicketStatus | str, *, actor: str = "system",
               data: dict | None = None) -> Ticket:
    """Move the ticket, or raise TransitionError. Writes one event named after the new status."""
    new = TicketStatus(new)
    if new not in allowed_from(db, ticket):
        raise TransitionError(f"ticket {ticket.id}: {ticket.status.value} -> {new.value} is not allowed")
    before = ticket.status
    payload = {"from": stage(db, ticket).value if new == S.ESCALATED else before.value, **(data or {})}
    ticket.status = new
    if new in FINAL:
        ticket.closed_at = utcnow()
    add_event(db, ticket, new.value, payload, actor)
    return ticket


def escalate(db: Session, ticket: Ticket, reason: str, *, actor: str = "system", data: dict | None = None) -> bool:
    """Mark the ticket for the owner. False when it is already escalated or final."""
    if ticket.status == S.ESCALATED or ticket.status in FINAL:
        return False
    transition(db, ticket, S.ESCALATED, actor=actor, data={"reason": reason, **(data or {})})
    audit.record(db, action="ticket_escalated", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=actor, after={"reason": reason})
    return True


def move(db: Session, ticket: Ticket, new: TicketStatus | str, **kwargs) -> bool:
    """transition() when it is allowed; False (and nothing written) when it is not or
    when the ticket is already there."""
    new = TicketStatus(new)
    if ticket.status == new or not can_transition(db, ticket, new):
        return False
    transition(db, ticket, new, **kwargs)
    return True


def cancel(db: Session, ticket_id: int, by_person_id: int | None, reason: str = "") -> Ticket:
    ticket = get(db, ticket_id)
    transition(db, ticket, S.CANCELLED, actor=_actor(by_person_id), data={"reason": reason[:500]})
    audit.record(db, action="ticket_cancelled", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=_actor(by_person_id), after={"reason": reason[:500]})
    return ticket


def _actor(person_id: int | None) -> str:
    return f"person:{person_id}" if person_id else "system"


# ----------------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------------
def get(db: Session, ticket_id: int, building_id: int | None = None) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or (building_id is not None and ticket.building_id != building_id):
        raise LookupError(f"ticket {ticket_id} not found")
    return ticket


def is_emergency(ticket: Ticket) -> bool:
    return ticket.urgency == TicketUrgency.EMERGENCY


def reporter_ids(db: Session, ticket: Ticket) -> list[int]:
    """The first reporter and everyone whose report was merged in, in order, no repeats."""
    ids: list[int] = [ticket.reporter_person_id] if ticket.reporter_person_id else []
    for event in events_of(db, ticket.id, "report_added"):
        if event.actor.startswith("person:"):
            person_id = int(event.actor.split(":", 1)[1])
            if person_id not in ids:
                ids.append(person_id)
    return ids


def reporters(db: Session, ticket: Ticket) -> list[Person]:
    people = [db.get(Person, person_id) for person_id in reporter_ids(db, ticket)]
    return [p for p in people if p is not None]


def photos(db: Session, ticket: Ticket) -> list[str]:
    return [e.data_json["media_path"] for e in events_of(db, ticket.id, "photo_added")
            if (e.data_json or {}).get("media_path")]


_MARKER = re.compile(r"\[[^\]]*\]")


def summary(ticket: Ticket, limit: int = 80) -> str:
    text = " ".join(_MARKER.sub(" ", ticket.description or "").split())      # drop "[הדייר צירף תמונה להודעה]"
    if ticket.location and ticket.location not in text:
        text = f"{text}, {ticket.location}" if text else ticket.location
    return text[:limit] or "תקלה"


def open_tickets(db: Session, building_id: int) -> list[Ticket]:
    return list(db.scalars(select(Ticket).where(Ticket.building_id == building_id, Ticket.status.notin_(FINAL))
                           .order_by(Ticket.opened_at, Ticket.id)))


def timeline(db: Session, ticket_id: int) -> list[dict]:
    """The events of a ticket, oldest first, for the dashboard and the scenario printout."""
    return [{"at": e.at, "actor": e.actor, "type": e.type, "data": e.data_json or {}} for e in events_of(db, ticket_id)]


def view(db: Session, ticket_id: int, building_id: int | None = None) -> dict:
    """One ticket for a dashboard screen: the row, who reported, the vendor and the timeline."""
    ticket = get(db, ticket_id, building_id)
    vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
    return {
        "id": ticket.id, "building_id": ticket.building_id, "category": ticket.category,
        "urgency": ticket.urgency.value, "status": ticket.status.value, "stage": stage(db, ticket).value,
        "location": ticket.location, "description": ticket.description, "opened_at": ticket.opened_at,
        "closed_at": ticket.closed_at, "scheduled_for": ticket.scheduled_for,
        "estimated_agorot": ticket.estimated_agorot, "approved_agorot": ticket.approved_agorot,
        "approved_by_person_id": ticket.approved_by_person_id, "reopened_count": ticket.reopened_count,
        "parent_ticket_id": ticket.parent_ticket_id,
        "vendor": {"id": vendor.id, "name": vendor.name, "phone": vendor.phone_e164} if vendor else None,
        "reporters": [{"person_id": p.id, "name": p.full_name} for p in reporters(db, ticket)],
        "photos": photos(db, ticket), "timeline": timeline(db, ticket_id),
    }


# ----------------------------------------------------------------------------
# Creating a ticket outside a conversation (committee member, recurring task, dashboard)
# ----------------------------------------------------------------------------
def create(db: Session, building_id: int, *, category: str, description: str, location: str | None = None,
           urgency: str = "normal", reporter_person_id: int | None = None, source: str = "system",
           extra: dict | None = None) -> Ticket:
    """A new ticket in status `new`, with its `opened` event. The caller runs intake
    (app.dispatch.jobs.intake) to merge duplicates and triage; nothing is sent from here."""
    if db.get(Building, building_id) is None:
        raise LookupError(f"building {building_id} not found")
    ticket = Ticket(building_id=building_id, reporter_person_id=reporter_person_id, category=category or "other",
                    urgency=TicketUrgency(urgency), location=(location or None) and location[:300],
                    description=(description or "")[:2000], status=S.NEW, opened_at=utcnow())
    db.add(ticket)
    db.flush()
    add_event(db, ticket, "opened", {"source": source, "kind": None, "trade": category if category != "other" else None,
                                     "reporter_person_id": reporter_person_id, **(extra or {})},
              _actor(reporter_person_id))
    audit.record(db, action="ticket_opened", entity="tickets", entity_id=ticket.id, building_id=building_id,
                 actor_name=_actor(reporter_person_id), after={"category": ticket.category, "urgency": ticket.urgency.value,
                                                                 "location": ticket.location, "source": source})
    return ticket


# ----------------------------------------------------------------------------
# Duplicates (plan 4.4 step 1): a second report of the same fault within 48 hours
# ----------------------------------------------------------------------------
_PREFIXES = "והבלמשכ"
_STOP = frozenset({"יש", "של", "את", "על", "לא", "זה", "גם", "כל", "עם", "אין", "מה", "ליד", "מול", "שוב", "כבר", "עוד",
                   "מאוד", "קומה", "בניין", "בבניין", "עובד", "עובדת", "תקלה", "בעיה", "חדר", "צריך"})
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def _tokens(text: str | None) -> tuple[set[str], set[str]]:
    """(words, numbers) of a text; a Hebrew word loses one leading prefix letter."""
    words: set[str] = set()
    numbers: set[str] = set()
    for raw in _WORD.findall((text or "").lower()):
        if raw.isdigit():
            numbers.add(raw)
            continue
        word = raw[1:] if len(raw) > 3 and raw[0] in _PREFIXES and "א" <= raw[0] <= "ת" else raw
        if len(word) >= 2 and word not in _STOP and raw not in _STOP:
            words.add(word)
    return words, numbers


def same_fault(a: Ticket, b: Ticket) -> bool:
    """Deterministic rule: same category, and the places agree. Places agree when at least
    half of the location words are shared ("לובי" and "לובי, ליד הדלת"; not "חדר מדרגות" and
    "חדר אשפה") and no number (a floor) contradicts; a report with no location agrees with
    any place only when the descriptions share two words. Tickets of the category "other"
    must share a description word as well."""
    if a.category != b.category:
        return False
    words_a, numbers_a = _tokens(a.location)
    words_b, numbers_b = _tokens(b.location)
    desc_a, _ = _tokens(a.description)
    desc_b, _ = _tokens(b.description)
    if numbers_a and numbers_b and numbers_a != numbers_b:
        return False
    shared_description = len(desc_a & desc_b)
    if words_a and words_b:
        if 2 * len(words_a & words_b) < len(words_a | words_b):
            return False
        return a.category != "other" or shared_description >= 1
    return shared_description >= 2


def emergency_kind(db: Session, ticket: Ticket) -> str | None:
    opened = last_event(db, ticket.id, "opened")
    return (opened.data_json or {}).get("kind") if opened else None


def find_duplicate(db: Session, ticket: Ticket) -> Ticket | None:
    """An earlier open ticket about the same fault, opened within the last 48 hours.
    Emergencies: an open emergency of the same kind in the building within the last
    EMERGENCY_DUPLICATE_WINDOW is the same incident (the on-call vendor is called once)."""
    emergency = is_emergency(ticket)
    since = ensure_utc(ticket.opened_at) - (EMERGENCY_DUPLICATE_WINDOW if emergency else DUPLICATE_WINDOW)
    candidates = db.scalars(select(Ticket).where(
        Ticket.building_id == ticket.building_id, Ticket.id != ticket.id, Ticket.status.notin_(FINAL),
        Ticket.opened_at >= since, Ticket.opened_at <= ticket.opened_at, Ticket.parent_ticket_id.is_(None))
        .order_by(Ticket.opened_at, Ticket.id))
    for candidate in candidates:
        if is_emergency(candidate) != emergency:
            continue
        if emergency:
            if candidate.category == ticket.category and emergency_kind(db, candidate) == emergency_kind(db, ticket):
                return candidate
        elif same_fault(candidate, ticket):
            return candidate
    return None


def merge_into(db: Session, duplicate: Ticket, target: Ticket) -> Ticket:
    """Fold a new report into the ticket that already exists. The existing ticket gets a
    `report_added` event of the second reporter (so it shows in their status) and the
    photos; the new row is cancelled and points at it (parent_ticket_id)."""
    actor = _actor(duplicate.reporter_person_id)
    add_event(db, target, "report_added", {"merged_ticket_id": duplicate.id, "text": (duplicate.description or "")[:1000],
                                           "location": duplicate.location}, actor)
    for path in photos(db, duplicate):
        add_event(db, target, "photo_added", {"media_path": path, "merged_ticket_id": duplicate.id}, actor)
    if not target.location and duplicate.location:
        target.location = duplicate.location
    if duplicate.urgency == TicketUrgency.URGENT and target.urgency == TicketUrgency.NORMAL:
        target.urgency = TicketUrgency.URGENT
        add_event(db, target, "urgency_raised", {"by_merged_ticket_id": duplicate.id})
    duplicate.parent_ticket_id = target.id
    transition(db, duplicate, S.CANCELLED, data={"reason": "merged", "merged_into": target.id})
    audit.record(db, action="ticket_merged", entity="tickets", entity_id=target.id, building_id=target.building_id,
                 after={"merged_ticket_id": duplicate.id, "reporters": reporter_ids(db, target)})
    return target
