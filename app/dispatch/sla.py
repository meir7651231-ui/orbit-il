"""Service targets and the timers around the vendor's visit (plan 4.4 steps 7 and 12).

Targets, counted from tickets.opened_at until the ticket is closed or cancelled:
    normal 7 days        urgent 48 hours        emergency 24 hours
A ticket past its target is marked `escalated` and the owner is told (once). The work
continues from where it was (app.dispatch.tickets: an escalated ticket keeps its stage).

Also here, all run from the hourly job ticket_sla_watch or the morning job
vendor_day_reminders, and all idempotent through ticket events:
    day_reminders          07:30  a reminder to every vendor with a visit today
    completion_requests    from 17:00 on the day of the visit, and once more the next day:
                           "done? please send a photo"
    work_order_followups   a work order with no agreed date: reminder 24 hours after it was
                           actually sent; after 48 the vendor "did not respond twice" and
                           the owner steps in
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import Building, EmergencyDispatch, Ticket, TicketStatus, TicketUrgency, Vendor
from app.core.timeutil import ensure_utc, format_datetime, to_local, utcnow
from app.dispatch import notify, tickets
from app.dispatch import texts as T

TARGETS = {TicketUrgency.NORMAL: timedelta(days=7), TicketUrgency.URGENT: timedelta(hours=48),
           TicketUrgency.EMERGENCY: timedelta(hours=24)}
COMPLETION_REQUEST_HOUR = 17
COMPLETION_REQUESTS_MAX = 2
WORK_ORDER_REMINDER_AFTER = timedelta(hours=24)
WORK_ORDER_OWNER_AFTER = timedelta(hours=48)


def deadline(ticket: Ticket) -> datetime:
    return ensure_utc(ticket.opened_at) + TARGETS[ticket.urgency]


def is_overdue(ticket: Ticket, now: datetime | None = None) -> bool:
    return ticket.status not in tickets.FINAL and ensure_utc(now or utcnow()) >= deadline(ticket)


def watch(db: Session, now: datetime | None = None) -> list[int]:
    """Escalate every open ticket that passed its target. Returns the ticket ids."""
    now = ensure_utc(now or utcnow())
    escalated: list[int] = []
    for ticket in db.scalars(select(Ticket).where(Ticket.status.notin_([*tickets.FINAL, TicketStatus.ESCALATED]))
                             .order_by(Ticket.id)):
        if not is_overdue(ticket, now):
            continue
        before = ticket.status
        if not tickets.escalate(db, ticket, "sla", data={"target_hours": int(TARGETS[ticket.urgency].total_seconds() // 3600)}):
            continue
        building = db.get(Building, ticket.building_id)
        vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
        notify.to_owner(db, "ticket_overdue",
                        T.owner_overdue(ticket.id, building.address, tickets.summary(ticket), T.URGENCY_HE[ticket.urgency.value],
                                        T.STATUS_HE.get(before.value, before.value), vendor.name if vendor else None),
                        building_id=building.id, detail={"ticket_id": ticket.id, "status": before.value},
                        dedupe_key=f"ticket_overdue:{ticket.id}")
        escalated.append(ticket.id)
    return escalated


def _scheduled_today(db: Session, now: datetime, *, or_earlier: bool = False) -> list[Ticket]:
    today = to_local(now).date()
    out = []
    for ticket in db.scalars(select(Ticket).where(Ticket.scheduled_for.is_not(None), Ticket.assigned_vendor_id.is_not(None),
                                                  Ticket.status.notin_(tickets.FINAL)).order_by(Ticket.id)):
        if tickets.stage(db, ticket) not in (TicketStatus.SCHEDULED, TicketStatus.IN_PROGRESS):
            continue
        day = to_local(ticket.scheduled_for).date()
        if day == today or (or_earlier and day < today):
            out.append(ticket)
    return out


def _done_today(db: Session, ticket: Ticket, type_: str, now: datetime) -> bool:
    today = to_local(now).date().isoformat()
    return any((e.data_json or {}).get("date") == today for e in tickets.events_of(db, ticket.id, type_))


def day_reminders(db: Session, now: datetime | None = None) -> int:
    """Morning of the visit: one reminder per ticket to its vendor (plan 4.4 step 7)."""
    now = ensure_utc(now or utcnow())
    sent = 0
    for ticket in _scheduled_today(db, now):
        if _done_today(db, ticket, "day_reminder", now):
            continue
        vendor = db.get(Vendor, ticket.assigned_vendor_id)
        building = db.get(Building, ticket.building_id)
        scheduled = tickets.last_event(db, ticket.id, "rescheduled") or tickets.last_event(db, ticket.id, "scheduled")
        known = bool(scheduled and (scheduled.data_json or {}).get("time_known"))
        when_text = format_datetime(ticket.scheduled_for) if known else T.TODAY
        notify.to_vendor(db, vendor, notify.T_VISIT_REMINDER,
                         T.visit_reminder(vendor.name, ticket.id, building.address, tickets.summary(ticket), when_text),
                         {"vendor_name": vendor.name, "ticket_id": ticket.id, "building_address": building.address,
                          "work_text": tickets.summary(ticket), "visit_time": when_text},
                         building_id=building.id, ticket=ticket, about="visit")
        tickets.add_event(db, ticket, "day_reminder", {"date": to_local(now).date().isoformat(), "vendor_id": vendor.id})
        sent += 1
    return sent


def completion_requests(db: Session, now: datetime | None = None) -> int:
    """End of the day of the visit: ask the vendor for "done" with a photo (plan 4.4 step 7)."""
    now = ensure_utc(now or utcnow())
    if to_local(now).hour < COMPLETION_REQUEST_HOUR:
        return 0
    sent = 0
    for ticket in _scheduled_today(db, now, or_earlier=True):
        scheduled = tickets.last_event(db, ticket.id, "rescheduled") or tickets.last_event(db, ticket.id, "scheduled")
        asked = [e for e in tickets.events_of(db, ticket.id, "completion_requested") if scheduled is None or e.id > scheduled.id]
        if _done_today(db, ticket, "completion_requested", now) or len(asked) >= COMPLETION_REQUESTS_MAX:
            continue                      # asked on the day and on the next one; after that the SLA watch takes over
        vendor = db.get(Vendor, ticket.assigned_vendor_id)
        building = db.get(Building, ticket.building_id)
        notify.to_vendor(db, vendor, notify.T_COMPLETION_REQUEST,
                         T.completion_request(vendor.name, ticket.id, building.address, tickets.summary(ticket)),
                         {"vendor_name": vendor.name, "ticket_id": ticket.id, "work_text": tickets.summary(ticket),
                          "request_text": T.COMPLETION_REQUEST_SHORT},
                         building_id=building.id, ticket=ticket, about="completion")
        tickets.add_event(db, ticket, "completion_requested", {"date": to_local(now).date().isoformat(), "vendor_id": vendor.id})
        sent += 1
    return sent


def work_order_followups(db: Session, now: datetime | None = None) -> dict:
    """A vendor who got a work order and named no date."""
    now = ensure_utc(now or utcnow())
    counts = {"reminded": 0, "owner": 0}
    for ticket in db.scalars(select(Ticket).where(Ticket.status == TicketStatus.ASSIGNED,
                                                  Ticket.urgency != TicketUrgency.EMERGENCY).order_by(Ticket.id)):
        assigned = tickets.last_event(db, ticket.id, "assigned")
        if assigned is None or ticket.assigned_vendor_id is None:
            continue
        sent_at = notify.contact_sent_at(db, ticket, ticket.assigned_vendor_id, "work_order")
        if sent_at is None:
            continue                                          # the order still waits for the sending window
        age = now - sent_at
        later = [e for e in tickets.events_of(db, ticket.id, "work_order_followup") if e.id > assigned.id]
        steps = {(e.data_json or {}).get("step") for e in later}
        vendor = db.get(Vendor, ticket.assigned_vendor_id)
        building = db.get(Building, ticket.building_id)
        if age >= WORK_ORDER_OWNER_AFTER and "owner" not in steps:
            tickets.add_event(db, ticket, "work_order_followup", {"step": "owner", "vendor_id": vendor.id})
            if tickets.escalate(db, ticket, "vendor_silent"):
                notify.to_owner(db, "ticket_needs_owner", T.owner_vendor_silent(ticket.id, building.address, vendor.name),
                                building_id=building.id, detail={"ticket_id": ticket.id, "vendor_id": vendor.id})
            counts["owner"] += 1
        elif age >= WORK_ORDER_REMINDER_AFTER and not steps:
            notify.to_vendor(db, vendor, notify.T_VISIT_REMINDER,
                             T.work_order_reminder(vendor.name, ticket.id, building.address, tickets.summary(ticket)),
                             {"vendor_name": vendor.name, "ticket_id": ticket.id, "building_address": building.address,
                              "work_text": tickets.summary(ticket), "visit_time": T.NOT_SET},
                             building_id=building.id, ticket=ticket, about="work_order_reminder")
            tickets.add_event(db, ticket, "work_order_followup", {"step": "reminder", "vendor_id": vendor.id})
            counts["reminded"] += 1
    return counts


# ----------------------------------------------------------------------------
# Figures for the dashboard and the monthly report (package 6)
# ----------------------------------------------------------------------------
def overview(db: Session, building_id: int, now: datetime | None = None) -> dict:
    """Open tickets of a building: counts by status, and the list with its deadline."""
    now = ensure_utc(now or utcnow())
    rows = []
    by_status: dict[str, int] = {}
    for ticket in tickets.open_tickets(db, building_id):
        by_status[ticket.status.value] = by_status.get(ticket.status.value, 0) + 1
        vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
        rows.append({"ticket_id": ticket.id, "category": ticket.category, "urgency": ticket.urgency.value,
                     "status": ticket.status.value, "stage": tickets.stage(db, ticket).value,
                     "summary": tickets.summary(ticket), "opened_at": ticket.opened_at, "deadline": deadline(ticket),
                     "overdue": is_overdue(ticket, now), "vendor_name": vendor.name if vendor else None,
                     "scheduled_for": ticket.scheduled_for})
    return {"open": len(rows), "by_status": by_status, "overdue": sum(1 for r in rows if r["overdue"]),
            "awaiting_approval": by_status.get(TicketStatus.AWAITING_APPROVAL.value, 0), "tickets": rows}


def monthly_stats(db: Session, building_id: int, period: str) -> dict:
    """Plan 4.7 step 2: tickets opened and closed in the month (YYYY-MM, local time), the
    average handling time of those closed, and the emergencies of the month."""
    opened = closed = 0
    hours: list[float] = []
    emergencies: list[dict] = []
    for ticket in db.scalars(select(Ticket).where(Ticket.building_id == building_id).order_by(Ticket.id)):
        if ticket.parent_ticket_id is not None:            # a duplicate report that was merged into another ticket
            continue
        if to_local(ticket.opened_at).strftime("%Y-%m") == period:
            opened += 1
            if ticket.urgency == TicketUrgency.EMERGENCY:
                rows = list(db.scalars(select(EmergencyDispatch).where(EmergencyDispatch.ticket_id == ticket.id)))
                accepted = tickets.last_event(db, ticket.id, "emergency_accepted")
                emergencies.append({"ticket_id": ticket.id, "summary": tickets.summary(ticket), "opened_at": ticket.opened_at,
                                    "attempts": len(rows), "status": ticket.status.value,
                                    "minutes_to_accept": (accepted.data_json or {}).get("minute") if accepted else None,
                                    "owner_called": any(r.vendor_id is None for r in rows)})
        if ticket.status == TicketStatus.CLOSED and ticket.closed_at is not None \
                and to_local(ticket.closed_at).strftime("%Y-%m") == period:
            closed += 1
            hours.append((ensure_utc(ticket.closed_at) - ensure_utc(ticket.opened_at)).total_seconds() / 3600)
    return {"period": period, "opened": opened, "closed": closed,
            "avg_hours_to_close": sum(hours) / len(hours) if hours else None, "emergencies": emergencies}
