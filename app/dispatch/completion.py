"""The end of a ticket (plan 4.4 steps 8-11): the vendor reports "done", the reporter is
asked whether the fault was fixed, the invoice becomes an expense, the ticket closes and
the vendor's rating is updated.

Order of money (deterministic, no model):
  * an invoice that arrives is only stored on the ticket (`invoice_received` event);
  * the expense is recorded when the ticket is VERIFIED (the reporter said yes, 48 hours
    passed with no answer, or there is no reporter to ask), through
    app.billing.expenses.record_expense. Accounting is package 3's: nothing here touches
    payment lists or the ledger;
  * "not fixed" reopens the ticket with no payment: no expense is recorded, the vendor
    is asked to come back (vendor terms 4.7), reopened_count goes up;
  * an expense within what a committee member already approved for this ticket is
    approved in that member's name; anything else (the instant limit, the emergency
    limit, an invoice above the approved amount) waits for a committee member
    ("אשר הוצאה N" or the dashboard);
  * a ticket that needs an invoice does not close without one (obstacle 9): the vendor
    is reminded, then the owner is told. Work under a service contract closes without
    an invoice of its own.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.billing import common, expenses
from app.billing.common import BillingError
from app.core import audit
from app.core.models import Building, Expense, Ticket, TicketEvent, TicketStatus, Vendor
from app.core.timeutil import ensure_utc, to_local, utcnow
from app.dispatch import notify, tickets, triage, vendor_quality
from app.dispatch import texts as T

VERIFY_AFTER = timedelta(hours=48)
INVOICE_REMINDER_EVERY = timedelta(hours=72)
INVOICE_REMINDERS_MAX = 2
REOPENS_TO_OWNER = 2

YES = frozenset({"כן", "כן טופל", "כן טופלה", "טופל", "טופלה", "תוקן", "תוקנה", "הכל בסדר", "הכול בסדר", "כן תודה",
                 "כן תודה רבה", "yes", "מאשר", "מאשרת", "סודר", "הסתדר"})
NO = frozenset({"לא", "לא טופל", "לא טופלה", "עדיין לא", "לא תוקן", "לא תוקנה", "עדיין לא טופל", "לא סודר", "no",
                "ממש לא", "עדיין לא תוקן", "הבעיה חזרה", "התקלה חזרה"})


# ----------------------------------------------------------------------------
# The vendor reports "done"
# ----------------------------------------------------------------------------
def mark_done(db: Session, ticket: Ticket, vendor: Vendor, *, photo: str | None = None, note: str = "") -> Ticket:
    actor = f"vendor:{vendor.id}"
    tickets.transition(db, ticket, TicketStatus.DONE_BY_VENDOR, actor=actor,
                       data={"photo": photo, "note": note[:500]})
    if photo:
        tickets.add_event(db, ticket, "done_photo", {"media_path": photo}, actor)
    ask_reporters(db, ticket)
    return ticket


def ask_reporters(db: Session, ticket: Ticket) -> None:
    """ "Was the fault fixed?" to everyone who reported it. With nobody to ask (a recurring
    task, a ticket opened by the system) the vendor's report is the verification."""
    people = [p for p in tickets.reporters(db, ticket) if p.phone_e164]
    if not people:
        verify(db, ticket, how="no_reporter")
        return
    rows = notify.to_reporters(db, ticket, notify.T_SATISFACTION,
                               lambda person: T.satisfaction_check(person.full_name, ticket.id, tickets.summary(ticket)),
                               {"ticket_summary": tickets.summary(ticket)})
    tickets.add_event(db, ticket, "satisfaction_asked", {"to_person_ids": [p.id for p in people],
                                                         "outbox_ids": [r.id for r in rows]})


# ----------------------------------------------------------------------------
# The reporter answers
# ----------------------------------------------------------------------------
def _in_stage(db: Session, wanted: TicketStatus, *, newest_first: bool = False) -> list[Ticket]:
    """Tickets at this stage of the work, including ones the SLA watch marked `escalated`."""
    order = Ticket.id.desc() if newest_first else Ticket.id
    rows = db.scalars(select(Ticket).where(Ticket.status.in_([wanted, TicketStatus.ESCALATED])).order_by(order))
    return [t for t in rows if tickets.stage(db, t) == wanted]


def _plain(text: str) -> str:
    return " ".join("".join(ch if ch.isalnum() or ch.isspace() else " " for ch in (text or "").lower()).split())


def pending_check(db: Session, person_id: int | None) -> Ticket | None:
    """The newest ticket of this person that waits for their "was it fixed?" answer."""
    if person_id is None:
        return None
    for ticket in _in_stage(db, TicketStatus.DONE_BY_VENDOR, newest_first=True):
        asked = tickets.last_event(db, ticket.id, "satisfaction_asked")
        done = tickets.last_event(db, ticket.id, "done_by_vendor")
        if asked is None or (done is not None and asked.id < done.id):
            continue
        if person_id in ((asked.data_json or {}).get("to_person_ids") or []):
            return ticket
    return None


def handle_reporter_reply(db: Session, sender: conv_mod.Sender, conversation, message, inbound) -> bool:
    """events.on_resident_message handler: a short yes / no from a person who was asked
    "was the fault fixed?" is taken here; anything else goes on to the resident agent."""
    answer = _plain(inbound.text)
    if answer not in YES and answer not in NO:
        return False
    ticket = pending_check(db, sender.person_id)
    if ticket is None:
        return False
    fixed = answer in YES
    reporter_answer(db, ticket, sender.person_id, fixed, inbound.text or "")
    conv_mod.reply(db, conversation, sender.phone, T.satisfaction_thanks(ticket.id) if fixed
                   else T.satisfaction_reopened(ticket.id))
    return True


def reporter_answer(db: Session, ticket: Ticket, person_id: int | None, fixed: bool, text: str = "") -> Ticket:
    actor = f"person:{person_id}" if person_id else "system"
    tickets.add_event(db, ticket, "satisfaction_answer", {"fixed": fixed, "text": text[:500]}, actor)
    if fixed:
        verify(db, ticket, how="reporter", actor=actor)
    else:
        reopen(db, ticket, actor=actor, note=text)
    return ticket


def verify(db: Session, ticket: Ticket, *, how: str, actor: str = "system") -> Ticket:
    """how: reporter | timeout | no_reporter | committee."""
    if tickets.stage(db, ticket) != TicketStatus.DONE_BY_VENDOR:
        return ticket
    tickets.transition(db, ticket, TicketStatus.VERIFIED, actor=actor, data={"how": how})
    finalize(db, ticket)
    return ticket


def reopen(db: Session, ticket: Ticket, *, actor: str = "system", note: str = "") -> Ticket:
    """The fault was not fixed: back to the vendor, no payment (plan 4.4 step 9)."""
    if tickets.stage(db, ticket) != TicketStatus.DONE_BY_VENDOR:
        raise tickets.TransitionError(f"ticket {ticket.id} is not waiting for verification")
    ticket.reopened_count += 1
    ticket.scheduled_for = None
    tickets.transition(db, ticket, TicketStatus.ASSIGNED, actor=actor,
                       data={"reopened": True, "reopened_count": ticket.reopened_count, "note": note[:500],
                             "vendor_id": ticket.assigned_vendor_id, "basis": triage.assignment_basis(db, ticket),
                             "approved_agorot": ticket.approved_agorot})
    audit.record(db, action="ticket_reopened", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=actor, after={"reopened_count": ticket.reopened_count, "note": note[:500]})
    vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
    building = db.get(Building, ticket.building_id)
    if vendor is not None:
        notify.to_vendor(db, vendor, notify.T_WORK_ORDER,
                         T.reopened_to_vendor(vendor.name, ticket.id, building.address, tickets.summary(ticket), note),
                         {"vendor_name": vendor.name, "ticket_id": ticket.id, "building_address": building.address,
                          "work_text": tickets.summary(ticket), "contact_text": T.contact_text(triage.contact_person(db, ticket)),
                          "price_text": T.REOPEN_PRICE_TEXT},
                         building_id=building.id, ticket=ticket, about="work_order",
                         emergency=tickets.is_emergency(ticket))
        vendor_quality.update_rating(db, vendor.id)
    if ticket.reopened_count >= REOPENS_TO_OWNER:
        notify.to_owner(db, "ticket_quality_dispute",
                        T.owner_reopened(ticket.id, building.address, vendor.name if vendor else "", ticket.reopened_count),
                        building_id=building.id, detail={"ticket_id": ticket.id, "reopened_count": ticket.reopened_count},
                        dedupe_key=f"reopened:{ticket.id}:{ticket.reopened_count}")
    return ticket


# ----------------------------------------------------------------------------
# Invoice -> expense -> close
# ----------------------------------------------------------------------------
def needs_invoice(db: Session, ticket: Ticket) -> bool:
    return ticket.assigned_vendor_id is not None and not triage.is_contract_work(db, ticket)


def invoice_event(db: Session, ticket: Ticket) -> TicketEvent | None:
    """The invoice of the current round of work (after the last reopening)."""
    last = tickets.last_event(db, ticket.id, "invoice_received")
    return last


def expense_of(db: Session, ticket: Ticket) -> Expense | None:
    return db.scalars(select(Expense).where(Expense.ticket_id == ticket.id).order_by(Expense.id.desc())).first()


def record_invoice(db: Session, ticket: Ticket, vendor: Vendor, *, file_path: str, amount_agorot: int | None,
                   invoice_number: str | None = None, message_id: int | None = None) -> TicketEvent:
    """Store the invoice the vendor sent. `amount_agorot` None = the amount is not known
    yet (the vendor is asked); set_invoice_amount() completes it."""
    event = tickets.add_event(db, ticket, "invoice_received", {
        "file_path": file_path, "amount_agorot": amount_agorot, "invoice_number": invoice_number,
        "message_id": message_id, "vendor_id": vendor.id}, f"vendor:{vendor.id}")
    finalize(db, ticket)
    return event


def set_invoice_amount(db: Session, ticket: Ticket, amount_agorot: int) -> None:
    event = invoice_event(db, ticket)
    if event is None:
        raise LookupError(f"ticket {ticket.id} has no invoice")
    event.data_json = {**(event.data_json or {}), "amount_agorot": amount_agorot}
    db.flush()
    finalize(db, ticket)


def finalize(db: Session, ticket: Ticket) -> bool:
    """Record the expense and close, when everything needed is there. True = closed."""
    if ticket.status != TicketStatus.VERIFIED:
        return False
    event = invoice_event(db, ticket)
    data = (event.data_json or {}) if event else {}
    wants_invoice = needs_invoice(db, ticket)
    if data.get("file_path") and data.get("amount_agorot") and expense_of(db, ticket) is None:
        _record_expense(db, ticket, data)
    if wants_invoice and expense_of(db, ticket) is None:
        return False
    close(db, ticket)
    return True


def _record_expense(db: Session, ticket: Ticket, invoice: dict) -> Expense:
    building = db.get(Building, ticket.building_id)
    amount = int(invoice["amount_agorot"])
    expense = expenses.record_expense(
        db, ticket.building_id, category=T.CATEGORY_HE.get(ticket.category, ticket.category), amount_agorot=amount,
        vendor_id=ticket.assigned_vendor_id, ticket_id=ticket.id, invoice_number=invoice.get("invoice_number"),
        invoice_file_path=invoice["file_path"], invoice_date=to_local(utcnow()).date())
    approved = ticket.approved_agorot or 0
    over = amount > approved
    auto = ticket.approved_by_person_id is not None and not over and triage.assignment_basis(db, ticket) == "quote"
    if auto:
        try:
            expenses.approve_expense(db, expense.id, ticket.approved_by_person_id)
        except BillingError:              # the member who approved the quote may no longer approve: ask the committee
            auto = False
    tickets.add_event(db, ticket, "expense_recorded", {"expense_id": expense.id, "amount_agorot": amount,
                                                       "approved_agorot": approved, "over_approved": over,
                                                       "auto_approved": auto})
    vendor = db.get(Vendor, ticket.assigned_vendor_id)
    if not auto:
        ref = f"הוצאה {expense.id}"
        body = T.expense_approval_request(expense.id, ticket.id, vendor.name, common.ils(amount), tickets.summary(ticket),
                                          common.ils(approved), over=over, emergency=tickets.is_emergency(ticket))
        notify.to_committee(db, building.id, notify.T_APPROVAL_REQUEST, lambda person: f"שלום {person.full_name},\n{body}",
                            {"building_address": building.address, "request_summary": f"חשבונית של {vendor.name}, קריאה {ticket.id}",
                             "request_amount": common.ils(amount), "request_ref": ref, "expense_id": expense.id,
                             "ticket_id": ticket.id},
                            file_path=invoice["file_path"], caption=T.invoice_caption(ticket.id, vendor.name))
    if over:
        notify.to_owner(db, "invoice_over_approved",
                        T.owner_invoice_over(ticket.id, vendor.name, common.ils(amount), common.ils(approved)),
                        building_id=building.id, detail={"ticket_id": ticket.id, "expense_id": expense.id})
    return expense


def close(db: Session, ticket: Ticket) -> Ticket:
    from app.dispatch import recurring

    tickets.transition(db, ticket, TicketStatus.CLOSED)
    if ticket.assigned_vendor_id:
        rating = vendor_quality.update_rating(db, ticket.assigned_vendor_id)
        tickets.add_event(db, ticket, "vendor_rated", {"vendor_id": ticket.assigned_vendor_id, "rating": rating})
    recurring.on_ticket_closed(db, ticket)
    audit.record(db, action="ticket_closed", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 after={"vendor_id": ticket.assigned_vendor_id, "reopened_count": ticket.reopened_count})
    return ticket


# ----------------------------------------------------------------------------
# Timers (job ticket_sla_watch, hourly)
# ----------------------------------------------------------------------------
def timeouts(db: Session, now: datetime | None = None) -> dict:
    """48 hours with no answer from the reporter = verified. A verified ticket that still
    has no invoice: remind the vendor every 72 hours, then tell the owner."""
    now = ensure_utc(now or utcnow())
    counts = {"verified": 0, "invoice_reminders": 0, "invoice_owner": 0}
    for ticket in _in_stage(db, TicketStatus.DONE_BY_VENDOR):
        asked = tickets.last_event(db, ticket.id, "satisfaction_asked")
        if asked is not None and now - ensure_utc(asked.at) >= VERIFY_AFTER:
            verify(db, ticket, how="timeout")
            counts["verified"] += 1
    for ticket in db.scalars(select(Ticket).where(Ticket.status == TicketStatus.VERIFIED).order_by(Ticket.id)):
        if finalize(db, ticket) or not needs_invoice(db, ticket):
            continue
        verified = tickets.last_event(db, ticket.id, "verified")
        reminders = [e for e in tickets.events_of(db, ticket.id, "invoice_reminder") if verified is None or e.id > verified.id]
        last = ensure_utc(reminders[-1].at if reminders else (verified.at if verified else ticket.opened_at))
        if now - last < INVOICE_REMINDER_EVERY:
            continue
        vendor = db.get(Vendor, ticket.assigned_vendor_id)
        if len(reminders) >= INVOICE_REMINDERS_MAX:
            if not tickets.has_event(db, ticket.id, "invoice_missing_owner"):
                tickets.add_event(db, ticket, "invoice_missing_owner", {})
                notify.to_owner(db, "invoice_missing", T.owner_invoice_missing(ticket.id, vendor.name),
                                building_id=ticket.building_id, detail={"ticket_id": ticket.id, "vendor_id": vendor.id})
                counts["invoice_owner"] += 1
            continue
        notify.to_vendor(db, vendor, notify.T_COMPLETION_REQUEST, T.invoice_reminder(vendor.name, ticket.id, tickets.summary(ticket)),
                         {"vendor_name": vendor.name, "ticket_id": ticket.id, "work_text": tickets.summary(ticket),
                          "request_text": T.INVOICE_REQUEST_SHORT},
                         building_id=ticket.building_id, ticket=ticket, about="invoice")
        tickets.add_event(db, ticket, "invoice_reminder", {"vendor_id": vendor.id, "n": len(reminders) + 1})
        counts["invoice_reminders"] += 1
    return counts
