"""Committee approvals of spending (plan 4.4 step 5, obstacle 14) and the WhatsApp commands
"אשר קריאה N" / "דחה קריאה N" / "אשר הצעה N" / "אשר הוצאה N".

Rules, all enforced in check_approver() before anything is written:

1. Only a committee member of the ticket's building with can_approve may approve.
2. Conflict of interest: a member may not approve a payment to a vendor that is
   themselves (same phone number as the vendor card).
3. Own unit (the rule package 3 adopted for warning letters and payment plans): when a
   ticket is recorded as serving one unit (the `opened` event carries "unit_id": a ticket
   opened by a committee member or the owner for work that benefits a specific unit), a
   member who is an owner or the payer of that unit may not approve it. Tickets opened
   from a resident's WhatsApp conversation are about the common property and carry no
   unit, so the rule does not block a chair from approving a repair they reported.

An approval sets tickets.approved_by_person_id and approved_agorot (the chosen quote
including VAT) and only then is the work order sent (app.dispatch.triage.send_work_order
refuses otherwise). A rejection escalates the ticket to the owner with the member's note.

No answer from the committee (obstacle 14): a reminder after 24 hours, every committee
member after 48, the owner after 96.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import committee_commands
from app.agent import conversation as conv_mod
from app.agent import texts as agent_texts
from app.billing import common, expenses
from app.billing.common import BillingError
from app.core import audit
from app.core.models import (
    Building,
    Expense,
    ExpenseStatus,
    Person,
    Quote,
    QuoteStatus,
    Ticket,
    TicketStatus,
    Vendor,
)
from app.core.timeutil import ensure_utc, utcnow
from app.dispatch import notify, quotes, tickets
from app.dispatch import texts as T

REMINDER_AFTER = timedelta(hours=24)
WIDEN_AFTER = timedelta(hours=48)
OWNER_AFTER = timedelta(hours=96)


class ApprovalError(PermissionError):
    """The person may not approve this (not an approver, a conflict of interest, own unit)."""


# ----------------------------------------------------------------------------
# Who may approve
# ----------------------------------------------------------------------------
def ticket_unit_id(db: Session, ticket: Ticket) -> int | None:
    opened = tickets.last_event(db, ticket.id, "opened")
    unit_id = (opened.data_json or {}).get("unit_id") if opened else None
    return int(unit_id) if unit_id else None


def conflict(db: Session, ticket: Ticket | None, person_id: int, vendor_id: int | None = None) -> str | None:
    """'vendor' / 'own_unit' when the person has an interest in this approval, else None."""
    person = db.get(Person, person_id)
    vendor = db.get(Vendor, vendor_id) if vendor_id else None
    if person is not None and vendor is not None and person.phone_e164 and person.phone_e164 == vendor.phone_e164:
        return "vendor"
    unit_id = ticket_unit_id(db, ticket) if ticket is not None else None
    if unit_id is not None and any(p.id == person_id for p in common.unit_people(db, unit_id)):
        return "own_unit"
    return None


def check_approver(db: Session, ticket: Ticket, person_id: int | None, *, vendor_id: int | None = None) -> None:
    if not common.is_committee_approver(db, ticket.building_id, person_id):
        raise ApprovalError("only a committee member of this building who may approve can approve spending")
    reason = conflict(db, ticket, person_id, vendor_id)
    if reason == "vendor":
        raise ApprovalError("a committee member cannot approve a payment to themselves")
    if reason == "own_unit":
        raise ApprovalError("a committee member cannot approve work for their own unit")


# ----------------------------------------------------------------------------
# Asking the committee
# ----------------------------------------------------------------------------
def request(db: Session, ticket: Ticket, *, resend: bool = False) -> dict:
    """Send the comparison and the recommendation to the committee members who may
    approve, with the PDF, and record `approval_requested`."""
    data = quotes.comparison(db, ticket.id)
    building = db.get(Building, ticket.building_id)
    recommended = next((r for r in data["rows"] if r["quote_id"] == data["recommended_quote_id"]), None)
    if recommended is None:
        raise ValueError(f"ticket {ticket.id} has no quote to approve")
    pdf_key = quotes.comparison_pdf(db, ticket.id)
    people = notify.committee_people(db, building.id)
    amount = common.ils(recommended["gross_agorot"])
    ref = f"קריאה {ticket.id}"
    body = T.approval_request(ticket.id, building.address, tickets.summary(ticket, 200), quotes.comparison_text(data),
                              data["reason_he"], amount, fewer=data["fewer_than_wanted"], wanted=data["wanted"],
                              received=data["received"], corrected=resend)
    notify.to_committee(db, building.id, notify.T_APPROVAL_REQUEST, lambda person: f"שלום {person.full_name},\n{body}",
                        {"building_address": building.address, "request_summary": f"{tickets.summary(ticket, 120)}, {ref}",
                         "request_amount": amount, "request_ref": ref, "ticket_id": ticket.id,
                         "quote_id": recommended["quote_id"]},
                        people=people, file_path=pdf_key, caption=T.comparison_caption(ticket.id))
    tickets.add_event(db, ticket, "approval_requested", {
        "quote_id": recommended["quote_id"], "gross_agorot": recommended["gross_agorot"], "pdf": pdf_key,
        "to_person_ids": [p.id for p in people], "resend": resend})
    if not people:
        notify.to_owner(db, "no_committee_approver", T.owner_no_approver(ticket.id, building.address),
                        building_id=building.id, detail={"ticket_id": ticket.id})
    return data


# ----------------------------------------------------------------------------
# Deciding
# ----------------------------------------------------------------------------
def approve(db: Session, ticket_id: int, person_id: int, *, quote_id: int | None = None, note: str = "") -> Ticket:
    """A committee member approves the recommended quote of a ticket, or another received
    quote (quote_id). The work order goes out at once."""
    ticket = tickets.get(db, ticket_id)
    if tickets.stage(db, ticket) != TicketStatus.AWAITING_APPROVAL or ticket.status in tickets.FINAL:
        raise ValueError("the ticket is not waiting for approval")
    if quote_id is None:
        quote_id = quotes.comparison(db, ticket_id)["recommended_quote_id"]
    quote = db.get(Quote, quote_id) if quote_id else None
    if quote is None or quote.ticket_id != ticket.id or quote.status != QuoteStatus.RECEIVED:
        raise ValueError("no such quote is waiting for approval on this ticket")
    check_approver(db, ticket, person_id, vendor_id=quote.vendor_id)
    actor = f"person:{person_id}"
    quotes.choose(db, ticket, quote, approved_by_person_id=person_id, actor=actor)
    tickets.add_event(db, ticket, "approved", {"quote_id": quote.id, "gross_agorot": ticket.approved_agorot,
                                               "note": note[:500]}, actor)
    audit.record(db, action="ticket_approved", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=actor, after={"quote_id": quote.id, "vendor_id": quote.vendor_id,
                                          "approved_agorot": ticket.approved_agorot, "note": note[:500]})
    return ticket


def reject(db: Session, ticket_id: int, person_id: int, note: str = "") -> Ticket:
    """A committee member rejects the request. The ticket goes to the owner, who can ask
    for more quotes (quotes.add_vendor_to_request), assign by hand or cancel."""
    ticket = tickets.get(db, ticket_id)
    if tickets.stage(db, ticket) != TicketStatus.AWAITING_APPROVAL or ticket.status in tickets.FINAL:
        raise ValueError("the ticket is not waiting for approval")
    if not common.is_committee_approver(db, ticket.building_id, person_id):
        raise ApprovalError("only a committee member of this building who may approve can reject spending")
    actor = f"person:{person_id}"
    building = db.get(Building, ticket.building_id)
    tickets.add_event(db, ticket, "approval_rejected", {"note": note[:500]}, actor)
    audit.record(db, action="ticket_approval_rejected", entity="tickets", entity_id=ticket.id,
                 building_id=ticket.building_id, actor_name=actor, after={"note": note[:500]})
    if tickets.escalate(db, ticket, "approval_rejected", actor=actor):
        notify.to_owner(db, "ticket_needs_owner", T.owner_approval_rejected(ticket.id, building.address, note),
                        building_id=building.id, detail={"ticket_id": ticket.id, "reason": "approval_rejected"})
    return ticket


def approve_expense(db: Session, expense_id: int, person_id: int) -> Expense:
    """Approve an expense that came from a ticket (wraps app.billing.expenses.approve_expense
    with the conflict-of-interest and own-unit checks)."""
    expense = db.get(Expense, expense_id)
    if expense is None:
        raise LookupError(f"expense {expense_id} not found")
    ticket = db.get(Ticket, expense.ticket_id) if expense.ticket_id else None
    reason = conflict(db, ticket, person_id, expense.vendor_id)
    if reason is not None:
        raise ApprovalError("a committee member cannot approve an expense they have an interest in")
    try:
        return expenses.approve_expense(db, expense_id, person_id)
    except BillingError as exc:
        raise ApprovalError(str(exc)) from exc


def pending(db: Session, building_id: int) -> dict:
    """What waits for a committee member in a building: tickets with their comparison, and
    expenses from tickets that are pending approval."""
    waiting = [t for t in tickets.open_tickets(db, building_id) if t.status == TicketStatus.AWAITING_APPROVAL]
    pending_expenses = [e for e in expenses.pending_approval(db, building_id) if e.ticket_id is not None]
    def requested_at(ticket: Ticket) -> datetime | None:
        event = tickets.last_event(db, ticket.id, "approval_requested")
        return event.at if event else None

    return {
        "tickets": [{"ticket_id": t.id, "summary": tickets.summary(t, 200), "comparison": quotes.comparison(db, t.id),
                     "requested_at": requested_at(t)} for t in waiting],
        "expenses": [{"expense_id": e.id, "ticket_id": e.ticket_id, "vendor_id": e.vendor_id, "category": e.category,
                      "amount_agorot": e.amount_agorot, "invoice_file_path": e.invoice_file_path,
                      "invoice_number": e.invoice_number} for e in pending_expenses],
    }


# ----------------------------------------------------------------------------
# No answer from the committee (job ticket_sla_watch, hourly)
# ----------------------------------------------------------------------------
def followups(db: Session, now: datetime | None = None) -> dict:
    now = ensure_utc(now or utcnow())
    counts = {"reminded": 0, "widened": 0, "owner": 0}
    for ticket in db.scalars(select(Ticket).where(Ticket.status == TicketStatus.AWAITING_APPROVAL).order_by(Ticket.id)):
        entered = tickets.last_event(db, ticket.id, "awaiting_approval")      # this round of approval
        requests = [e for e in tickets.events_of(db, ticket.id, "approval_requested")
                    if entered is None or e.id > entered.id]
        if not requests:
            continue
        age = now - ensure_utc(requests[0].at)
        done = {(e.data_json or {}).get("step") for e in tickets.events_of(db, ticket.id, "approval_followup")
                if entered is None or e.id > entered.id}
        building = db.get(Building, ticket.building_id)
        ref = f"קריאה {ticket.id}"
        params = {"building_address": building.address, "request_summary": f"{tickets.summary(ticket, 120)}, {ref}",
                  "request_amount": common.ils((requests[-1].data_json or {}).get("gross_agorot")),
                  "request_ref": ref, "ticket_id": ticket.id}
        if age >= OWNER_AFTER and "owner" not in done:
            tickets.add_event(db, ticket, "approval_followup", {"step": "owner"})
            if tickets.escalate(db, ticket, "approval_timeout"):
                notify.to_owner(db, "ticket_needs_owner", T.owner_approval_timeout(ticket.id, building.address),
                                building_id=building.id, detail={"ticket_id": ticket.id, "reason": "approval_timeout"})
            counts["owner"] += 1
        elif age >= WIDEN_AFTER and "widen" not in done:
            everyone = common.committee_people(db, building.id)
            notify.to_committee(db, building.id, notify.T_APPROVAL_REQUEST,
                                lambda person, t=ticket: T.approval_reminder(person.full_name, t.id, tickets.summary(t), second=True),
                                params, people=everyone)
            tickets.add_event(db, ticket, "approval_followup", {"step": "widen", "to_person_ids": [p.id for p in everyone]})
            counts["widened"] += 1
        elif age >= REMINDER_AFTER and "reminder" not in done and "widen" not in done:
            notify.to_committee(db, building.id, notify.T_APPROVAL_REQUEST,
                                lambda person, t=ticket: T.approval_reminder(person.full_name, t.id, tickets.summary(t), second=False),
                                params)
            tickets.add_event(db, ticket, "approval_followup", {"step": "reminder"})
            counts["reminded"] += 1
    return counts


# ----------------------------------------------------------------------------
# WhatsApp commands of a committee member (registered with app.agent.committee_commands)
# ----------------------------------------------------------------------------
def _decide_ticket(db: Session, sender: conv_mod.Sender, ticket_id: int, approve_it: bool, note: str,
                   quote_id: int | None = None) -> str:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or ticket.building_id not in sender.approver_building_ids:
        return agent_texts.COMMAND_NOT_FOUND
    try:
        if approve_it:
            approve(db, ticket.id, sender.person_id, quote_id=quote_id, note=note)
            vendor = db.get(Vendor, ticket.assigned_vendor_id)
            return T.approved_reply(ticket.id, vendor.name, common.ils(ticket.approved_agorot))
        reject(db, ticket.id, sender.person_id, note)
        return T.rejected_reply(ticket.id)
    except ApprovalError:
        return T.APPROVAL_CONFLICT
    except (ValueError, LookupError):
        return T.APPROVAL_NOT_WAITING


@committee_commands.register("ticket", aliases=("קריאה", "קריאת שירות", "קריאת השירות", "תיקון"))
def _command_ticket(db: Session, sender: conv_mod.Sender, ref_id: int, approve_it: bool, note: str) -> str:
    return _decide_ticket(db, sender, ref_id, approve_it, note)


@committee_commands.register("quote", aliases=("הצעה", "הצעת מחיר", "הצעת המחיר"))
def _command_quote(db: Session, sender: conv_mod.Sender, ref_id: int, approve_it: bool, note: str) -> str:
    """ref_id is quotes.id: approving it chooses that quote; rejecting rejects the whole request."""
    quote = db.get(Quote, ref_id)
    if quote is None:
        return agent_texts.COMMAND_NOT_FOUND
    return _decide_ticket(db, sender, quote.ticket_id, approve_it, note, quote_id=quote.id)


@committee_commands.register("expense", aliases=("הוצאה", "חשבונית"))
def _command_expense(db: Session, sender: conv_mod.Sender, ref_id: int, approve_it: bool, note: str) -> str:
    expense = db.get(Expense, ref_id)
    if expense is None or expense.building_id not in sender.approver_building_ids:
        return agent_texts.COMMAND_NOT_FOUND
    if expense.status != ExpenseStatus.PENDING_APPROVAL:
        return T.EXPENSE_ALREADY_DECIDED
    if not approve_it:
        audit.record(db, action="expense_rejected", entity="expenses", entity_id=expense.id, building_id=expense.building_id,
                     actor_name=f"person:{sender.person_id}", after={"note": note[:500]})
        notify.to_owner(db, "expense_rejected", T.owner_expense_rejected(expense.id, common.ils(expense.amount_agorot), note),
                        building_id=expense.building_id, detail={"expense_id": expense.id})
        return T.expense_rejected_reply(expense.id)
    try:
        approve_expense(db, expense.id, sender.person_id)
    except ApprovalError:
        return T.APPROVAL_CONFLICT
    return T.expense_approved_reply(expense.id, common.ils(expense.amount_agorot))
