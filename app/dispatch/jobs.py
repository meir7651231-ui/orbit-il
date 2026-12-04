"""Wiring of package 5. Importing this module (app.main.EXTENSION_MODULES) registers:

  app.agent.events     on_ticket_opened, on_emergency_reported, on_ticket_updated,
                       on_vendor_message, on_resident_message, and the two providers the
                       resident agent reads (ticket status, schedule)
  app.core.hooks       on_voice_result (POST /webhooks/voice)
  app.core.scheduler   ticket_sla_watch, quote_followups, recurring_tasks_open,
                       vendor_day_reminders, vendor_license_expiry_watch, and
                       emergency_escalation_watch (added to the schedule by this package)
  committee commands   "אשר/דחה קריאה N", "... הצעה N", "... הוצאה N" (app.dispatch.approvals)

Registering on_emergency_reported is what switches off the agent's own fallback alert to
the owner and the committee (docs/wp4-handoff.md): from here on the dispatch of
app.dispatch.emergency tells them.

The handlers run inside the transaction of the inbound WhatsApp webhook and never commit.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.agent import events
from app.core import hooks, scheduler
from app.core.models import Ticket, TicketEvent, TicketStatus, Vendor
from app.core.timeutil import to_local, utcnow
from app.dispatch import (
    approvals,  # noqa: F401  (registers the committee commands)
    completion,
    emergency,
    notify,
    quotes,
    recurring,
    sla,
    tickets,
    triage,
    vendor_agent,
    vendor_quality,
)
from app.dispatch import texts as T


# ----------------------------------------------------------------------------
# Intake: every new ticket passes here once
# ----------------------------------------------------------------------------
def intake(db: Session, ticket: Ticket, info: dict | None = None, *, estimate_agorot: int | None = None) -> Ticket:
    """Merge a duplicate report into the existing ticket, or start the work on a new one:
    emergency dispatch for an emergency, triage for everything else. Returns the ticket
    that carries the work (the existing one when the report was merged)."""
    existing = tickets.find_duplicate(db, ticket)
    if existing is not None:
        tickets.merge_into(db, ticket, existing)
        if tickets.is_emergency(existing):
            emergency.forward_detail(db, existing, T.second_report(ticket.description or "", ticket.location))
        return existing
    if tickets.is_emergency(ticket):
        emergency.start(db, ticket, info)
    else:
        triage.triage(db, ticket, estimate_agorot)
    return ticket


def open_ticket(db: Session, building_id: int, *, category: str, description: str, location: str | None = None,
                urgency: str = "normal", reporter_person_id: int | None = None, unit_id: int | None = None,
                estimate_agorot: int | None = None, source: str = "dashboard") -> Ticket:
    """Open a ticket from outside a conversation (a committee member on behalf of a
    resident, the owner, the dashboard) and run intake. `unit_id` marks work that serves
    one unit (see app.dispatch.approvals, own-unit rule)."""
    ticket = tickets.create(db, building_id, category=category, description=description, location=location,
                            urgency=urgency, reporter_person_id=reporter_person_id, source=source,
                            extra={"unit_id": unit_id} if unit_id else None)
    return intake(db, ticket, estimate_agorot=estimate_agorot)


def cancel_ticket(db: Session, ticket_id: int, by_person_id: int | None, reason: str = "") -> Ticket:
    """Cancel a ticket (dashboard): the vendor who was assigned, every vendor who was asked
    for a quote and the reporters are told. The route must check the building first."""
    ticket = tickets.get(db, ticket_id)
    vendor_ids = [ticket.assigned_vendor_id] if ticket.assigned_vendor_id else []
    for quote in quotes.of_ticket(db, ticket.id):
        if quote.status.value in ("requested", "received") and quote.vendor_id not in vendor_ids:
            vendor_ids.append(quote.vendor_id)
        if quote.status.value == "requested":
            quotes.mark_requested_closed(db, quote)
    tickets.cancel(db, ticket.id, by_person_id, reason)
    for vendor_id in vendor_ids:
        vendor = db.get(Vendor, vendor_id)
        notify.to_vendor(db, vendor, notify.T_COMPLETION_REQUEST, T.cancelled_to_vendor(vendor.name, ticket.id, tickets.summary(ticket)),
                         {"vendor_name": vendor.name, "ticket_id": ticket.id, "work_text": tickets.summary(ticket),
                          "request_text": T.CANCELLED_TO_VENDOR},
                         building_id=ticket.building_id, ticket=ticket, about="cancelled", emergency=tickets.is_emergency(ticket))
    notify.to_reporters(db, ticket, notify.T_TICKET_UPDATE,
                        lambda person: T.cancelled_to_reporter(person.full_name, ticket.id, tickets.summary(ticket)),
                        {"ticket_summary": tickets.summary(ticket), "status_text": T.CANCELLED_STATUS,
                         "detail_text": T.CANCELLED_DETAIL})
    return ticket


@events.on_ticket_opened
def _on_ticket_opened(db: Session, ticket: Ticket, info: dict) -> None:
    with notify.after_reply():
        intake(db, ticket, info)


@events.on_emergency_reported
def _on_emergency_reported(db: Session, ticket: Ticket, info: dict) -> None:
    with notify.after_reply():
        intake(db, ticket, info)


@events.on_ticket_updated
def _on_ticket_updated(db: Session, ticket: Ticket, event: TicketEvent) -> None:
    """A reporter added a detail. In an emergency it goes straight to whoever is handling it."""
    target = db.get(Ticket, ticket.parent_ticket_id) if ticket.parent_ticket_id else ticket
    if target is None or target.status in tickets.FINAL or not tickets.is_emergency(target):
        return
    data = event.data_json or {}
    if event.type in ("detail_added", "note_added") and data.get("text"):
        emergency.forward_detail(db, target, data["text"])


@events.on_vendor_message
def _on_vendor_message(db: Session, vendor: Vendor, conversation, message, inbound) -> bool:
    return vendor_agent.handle(db, vendor, conversation, message, inbound)


@events.on_resident_message
def _on_resident_message(db: Session, sender, conversation, message, inbound) -> bool:
    return completion.handle_reporter_reply(db, sender, conversation, message, inbound)


@hooks.on_voice_result
def _on_voice_result(db: Session, result: dict) -> None:
    emergency.on_voice_result(db, result)


# ----------------------------------------------------------------------------
# What the resident agent shows (docs/wp4-handoff.md)
# ----------------------------------------------------------------------------
def ticket_status(db: Session, ticket_id: int) -> dict:
    """events.set_ticket_status_provider: only facts that are recorded. No arrival time is
    returned unless the vendor gave one."""
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        return {}
    note = None
    if ticket.parent_ticket_id is not None:
        merged_id = ticket.id
        ticket = db.get(Ticket, ticket.parent_ticket_id)
        note = T.status_merged(merged_id, ticket.id)
    out: dict = {}
    vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
    current = tickets.stage(db, ticket)
    if note:
        out["status_he"] = f"{note} {T.STATUS_HE.get(ticket.status.value, ticket.status.value)}"
    if vendor is not None:
        out["vendor_name"] = vendor.name
    if tickets.is_emergency(ticket):
        dispatch = emergency.state(db, ticket.id)
        if dispatch is not None and dispatch["accepted_vendor_id"] and current == TicketStatus.ASSIGNED:
            out.setdefault("status_he", T.STATUS_VENDOR_COMING)
            if dispatch["eta_minutes"] is not None:
                out["expected_arrival_text"] = T.eta_from(dispatch["eta_minutes"], to_local(dispatch["eta_at"]))
            else:
                out["last_update_he"] = T.STATUS_NO_ETA_YET
        elif dispatch is not None and not dispatch["accepted_vendor_id"]:
            out.setdefault("status_he", T.STATUS_OWNER_HANDLING if dispatch["owner_called"] else T.STATUS_CALLING)
    if ticket.scheduled_for is not None and current in (TicketStatus.SCHEDULED, TicketStatus.IN_PROGRESS):
        scheduled = tickets.last_event(db, ticket.id, "rescheduled") or tickets.last_event(db, ticket.id, "scheduled")
        data = (scheduled.data_json or {}) if scheduled else {}
        if data.get("time_known"):
            out["scheduled_for"] = ticket.scheduled_for
        else:
            out["expected_arrival_text"] = data.get("when_text") or T.weekday_date(to_local(ticket.scheduled_for).date())
    if current == TicketStatus.ASSIGNED and not tickets.is_emergency(ticket):
        out["last_update_he"] = T.STATUS_WAITING_DATE
    elif current == TicketStatus.DONE_BY_VENDOR:
        out["last_update_he"] = T.STATUS_WAITING_CONFIRMATION
    return out


events.set_ticket_status_provider(ticket_status)
events.set_schedule_provider(recurring.schedule)


# ----------------------------------------------------------------------------
# Scheduled jobs (plan 5.4)
# ----------------------------------------------------------------------------
@scheduler.job("ticket_sla_watch")
def ticket_sla_watch(db: Session, now: datetime) -> dict:
    """Hourly: targets, the 48-hour verification, missing invoices, approvals with no
    answer, work orders with no date, and the end-of-day "done?" request."""
    return {"verified_and_invoices": completion.timeouts(db, now), "approvals": approvals.followups(db, now),
            "work_orders": sla.work_order_followups(db, now), "completion_requests": sla.completion_requests(db, now),
            "escalated": sla.watch(db, now)}


@scheduler.job("quote_followups")
def quote_followups(db: Session, now: datetime) -> dict:
    return quotes.followups(db, now)


@scheduler.job("recurring_tasks_open")
def recurring_tasks_open(db: Session, now: datetime) -> list[int]:
    return [ticket.id for ticket in recurring.open_due(db, now)]


@scheduler.job("vendor_day_reminders")
def vendor_day_reminders(db: Session, now: datetime) -> dict:
    """07:30: reminders for today's visits, and the incident reports of last night's emergencies."""
    return {"reminders": sla.day_reminders(db, now), "incident_reports": emergency.send_incident_reports(db, now)}


@scheduler.job("vendor_license_expiry_watch")
def vendor_license_expiry_watch(db: Session, now: datetime) -> list[dict]:
    return vendor_quality.expiry_watch(db, now)


@scheduler.job("emergency_escalation_watch")
def emergency_escalation_watch(db: Session, now: datetime) -> int:
    """Every minute: the 5 / 10 / 15 minute steps of open emergencies. Uses the real
    clock at the moment it runs, not the scheduler's planned time."""
    return emergency.tick(db, utcnow())
