"""Vendor eligibility, availability, rating and the licence / insurance watch.

Eligibility (vendor terms 3.4, acceptance criterion 7): a vendor whose registered licence
or insurance date has passed, or who is not active, is never assigned, never asked for a
quote and never called for an emergency. Each time such a vendor would have been chosen
the owner is alerted (once a day per vendor and building). A date that was never entered
does not block (not every trade needs a licence); the weekly watch reports missing
insurance dates to the owner instead.

Availability on Shabbat and holidays (obstacle 22, vendor terms 6.2): a vendor with
available_shabbat_holidays = False is not called from 14:00 on the eve of a rest day until
the end of the rest day. The window is deliberately wider than Shabbat itself (package 2
has no sunset times): a vendor who said no is never called by mistake; the cost is that
the next on-call vendor, or the owner, is called a little earlier or later than strictly
necessary.

Rating (plan 4.4 step 11, vendor terms 10.1): 1.0 to 5.0, recomputed when a ticket closes,
from the vendor's last RATING_WINDOW closed tickets:
    5.0 - 2.0 * (share reopened) - 1.5 * (share finished after the scheduled day)
        - 1.0 * (share of quote requests and emergency calls that went unanswered)
A vendor with no closed ticket keeps the rating that was entered by hand.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import timeutil
from app.core.config import get_settings
from app.core.models import (
    BuildingVendor,
    DispatchResult,
    EmergencyDispatch,
    Expense,
    Quote,
    QuoteStatus,
    Ticket,
    TicketStatus,
    Vendor,
)
from app.core.timeutil import format_date, local_today, to_local, utcnow
from app.dispatch import notify, tickets
from app.dispatch import texts as T

RATING_WINDOW = 20
EXPIRY_WARNING_DAYS = 30
MISSED_CALLS_TO_REPLACE = 2          # obstacle 8: an on-call vendor who failed twice is replaced


# ----------------------------------------------------------------------------
# Eligibility and availability
# ----------------------------------------------------------------------------
def ineligible_reason(vendor: Vendor, today: date | None = None) -> str | None:
    """None when the vendor may be given work; otherwise 'inactive', 'license_expired' or
    'insurance_expired'."""
    today = today or local_today()
    if not vendor.active:
        return "inactive"
    if vendor.license_expiry is not None and vendor.license_expiry < today:
        return "license_expired"
    if vendor.insurance_expiry is not None and vendor.insurance_expiry < today:
        return "insurance_expired"
    return None


def is_eligible(vendor: Vendor, today: date | None = None) -> bool:
    return ineligible_reason(vendor, today) is None


def alert_ineligible(db: Session, vendor: Vendor, building_id: int | None, context: str,
                     ticket: Ticket | None = None) -> None:
    """Tell the owner that a vendor was skipped because a document expired."""
    reason = ineligible_reason(vendor)
    if reason is None or reason == "inactive":
        return
    expiry = vendor.license_expiry if reason == "license_expired" else vendor.insurance_expiry
    if ticket is not None:
        tickets.add_event(db, ticket, "vendor_skipped", {"vendor_id": vendor.id, "reason": reason})
    notify.to_owner(db, "vendor_not_eligible", T.owner_vendor_ineligible(vendor.name, reason, format_date(expiry), context),
                    building_id=building_id, detail={"vendor_id": vendor.id, "reason": reason,
                                                     "ticket_id": ticket.id if ticket else None},
                    dedupe_key=f"vendor_not_eligible:{vendor.id}:{building_id}:{local_today().isoformat()}")


def is_rest_time(now: datetime | None = None) -> bool:
    """Shabbat or holiday for the purpose of calling a vendor who does not work then."""
    loc = to_local(now or utcnow())
    if timeutil.is_rest_day(loc.date()):
        return True
    return timeutil.is_rest_day(loc.date() + timedelta(days=1)) and loc.hour >= get_settings().SHABBAT_EVE_START_HOUR


def is_available_now(vendor: Vendor, now: datetime | None = None) -> bool:
    return vendor.available_shabbat_holidays or not is_rest_time(now)


# ----------------------------------------------------------------------------
# Performance and rating
# ----------------------------------------------------------------------------
def _closed_tickets(db: Session, vendor_id: int, building_id: int | None, limit: int | None) -> list[Ticket]:
    stmt = (select(Ticket).where(Ticket.assigned_vendor_id == vendor_id, Ticket.status == TicketStatus.CLOSED)
            .order_by(Ticket.closed_at.desc(), Ticket.id.desc()))
    if building_id is not None:
        stmt = stmt.where(Ticket.building_id == building_id)
    if limit:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def _was_late(db: Session, ticket: Ticket) -> bool:
    """Finished after the day that was scheduled."""
    done = tickets.last_event(db, ticket.id, "done_by_vendor")
    if done is None or ticket.scheduled_for is None:
        return False
    return to_local(done.at).date() > to_local(ticket.scheduled_for).date()


def performance(db: Session, vendor_id: int, building_id: int | None = None, *, window: int | None = None) -> dict:
    """Figures for the vendor screen and the monthly report (package 6). With building_id:
    only that building's tickets. Amounts in agorot; shares between 0 and 1; hours as float."""
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise LookupError(f"vendor {vendor_id} not found")
    closed = _closed_tickets(db, vendor_id, building_id, window)
    reopened = sum(1 for t in closed if t.reopened_count)
    late = sum(1 for t in closed if _was_late(db, t))
    hours = [(t.closed_at - t.opened_at).total_seconds() / 3600 for t in closed if t.closed_at]

    quotes_stmt = select(Quote).join(Ticket, Ticket.id == Quote.ticket_id).where(Quote.vendor_id == vendor_id)
    calls_stmt = (select(EmergencyDispatch).join(Ticket, Ticket.id == EmergencyDispatch.ticket_id)
                  .where(EmergencyDispatch.vendor_id == vendor_id))
    expenses_stmt = select(Expense).where(Expense.vendor_id == vendor_id, Expense.ticket_id.is_not(None))
    open_stmt = select(Ticket).where(Ticket.assigned_vendor_id == vendor_id, Ticket.status.notin_(tickets.FINAL))
    if building_id is not None:
        quotes_stmt = quotes_stmt.where(Ticket.building_id == building_id)
        calls_stmt = calls_stmt.where(Ticket.building_id == building_id)
        expenses_stmt = expenses_stmt.where(Expense.building_id == building_id)
        open_stmt = open_stmt.where(Ticket.building_id == building_id)
    quotes = list(db.scalars(quotes_stmt))
    answered_quotes = [q for q in quotes if q.status in (QuoteStatus.RECEIVED, QuoteStatus.CHOSEN, QuoteStatus.REJECTED)]
    unanswered_quotes = [q for q in quotes if q.status == QuoteStatus.NO_RESPONSE]
    by_ticket: dict[int, list[EmergencyDispatch]] = {}
    for row in db.scalars(calls_stmt):
        by_ticket.setdefault(row.ticket_id, []).append(row)
    emergencies = len(by_ticket)
    accepted = sum(1 for rows in by_ticket.values() if any(r.result == DispatchResult.ACCEPTED for r in rows))
    missed = sum(1 for rows in by_ticket.values()
                 if rows and all(r.result in (DispatchResult.NO_ANSWER, DispatchResult.DECLINED) for r in rows))
    asked = len(answered_quotes) + len(unanswered_quotes) + emergencies
    return {
        "vendor_id": vendor.id, "name": vendor.name, "trade": vendor.trade.value, "rating": vendor.rating,
        "eligible": is_eligible(vendor), "ineligible_reason": ineligible_reason(vendor),
        "license_expiry": vendor.license_expiry, "insurance_expiry": vendor.insurance_expiry,
        "tickets_closed": len(closed), "tickets_open": len(list(db.scalars(open_stmt))),
        "reopened": reopened, "late": late,
        "reopen_rate": reopened / len(closed) if closed else 0.0,
        "late_rate": late / len(closed) if closed else 0.0,
        "on_time_rate": 1 - late / len(closed) if closed else None,
        "avg_hours_to_close": sum(hours) / len(hours) if hours else None,
        "quotes_requested": len(quotes), "quotes_answered": len(answered_quotes), "quotes_unanswered": len(unanswered_quotes),
        "emergency_calls": emergencies, "emergency_accepted": accepted, "emergency_missed": missed,
        "no_response_rate": (len(unanswered_quotes) + missed) / asked if asked else 0.0,
        "total_invoiced_agorot": sum(e.amount_agorot for e in db.scalars(expenses_stmt)),
    }


def compute_rating(db: Session, vendor_id: int) -> float | None:
    """The formula in the module docstring; None when the vendor has no closed ticket."""
    figures = performance(db, vendor_id, window=RATING_WINDOW)
    if not figures["tickets_closed"]:
        return None
    score = 5.0 - 2.0 * figures["reopen_rate"] - 1.5 * figures["late_rate"] - 1.0 * figures["no_response_rate"]
    return round(max(1.0, min(5.0, score)), 2)


def update_rating(db: Session, vendor_id: int) -> float | None:
    vendor = db.get(Vendor, vendor_id)
    rating = compute_rating(db, vendor_id)
    if vendor is not None and rating is not None:
        vendor.rating = rating
    return rating


def building_vendors(db: Session, building_id: int) -> list[dict]:
    """Every vendor linked to a building with its figures there (for the vendors screen)."""
    out = []
    for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id).order_by(BuildingVendor.id)):
        row = performance(db, link.vendor_id, building_id)
        row.update({"is_default": link.is_default, "is_on_call": link.is_on_call, "on_call_priority": link.on_call_priority,
                    "has_contract": link.contract_monthly_agorot is not None,
                    "contract_monthly_agorot": link.contract_monthly_agorot, "contract_end_date": link.contract_end_date,
                    "building_trade": link.trade.value})
        out.append(row)
    return out


def consecutive_missed_calls(db: Session, vendor_id: int) -> int:
    """How many of the vendor's most recent emergency calls, in a row, went unanswered."""
    by_ticket: dict[int, list[EmergencyDispatch]] = {}
    for row in db.scalars(select(EmergencyDispatch).where(EmergencyDispatch.vendor_id == vendor_id)
                          .order_by(EmergencyDispatch.id.desc())):
        by_ticket.setdefault(row.ticket_id, []).append(row)
    count = 0
    for rows in by_ticket.values():                       # newest ticket first
        if any(r.result == DispatchResult.ACCEPTED for r in rows):
            break
        if all(r.result == DispatchResult.NO_ANSWER for r in rows):
            count += 1
        else:
            break
    return count


# ----------------------------------------------------------------------------
# Weekly watch (job vendor_license_expiry_watch)
# ----------------------------------------------------------------------------
def expiry_watch(db: Session, now: datetime | None = None) -> list[dict]:
    """Remind each active vendor whose licence or insurance expires within 30 days (or
    has expired), and give the owner one list. Returns the findings."""
    today = to_local(now or utcnow()).date()
    soon = today + timedelta(days=EXPIRY_WARNING_DAYS)
    findings: list[dict] = []
    for vendor in db.scalars(select(Vendor).where(Vendor.active.is_(True)).order_by(Vendor.id)):
        linked = db.scalar(select(BuildingVendor.id).where(BuildingVendor.vendor_id == vendor.id).limit(1)) is not None
        for kind, expiry in (("license", vendor.license_expiry), ("insurance", vendor.insurance_expiry)):
            if expiry is None:
                if kind == "insurance" and linked:
                    findings.append({"vendor_id": vendor.id, "name": vendor.name, "kind": kind, "state": "missing",
                                     "expiry": None})
                continue
            if expiry > soon:
                continue
            state = "expired" if expiry < today else "expiring"
            findings.append({"vendor_id": vendor.id, "name": vendor.name, "kind": kind, "state": state, "expiry": expiry})
            notify.to_vendor(db, vendor, notify.T_DOCUMENT_EXPIRY,
                             T.vendor_document_expiry(vendor.name, kind, format_date(expiry), state == "expired"),
                             {"vendor_name": vendor.name, "document": T.DOCUMENT_HE[kind], "expiry_date": format_date(expiry)})
    if findings:
        notify.to_owner(db, "vendor_documents_watch", T.owner_expiry_list(findings),
                        detail={"findings": [{**f, "expiry": f["expiry"].isoformat() if f["expiry"] else None}
                                             for f in findings]})
    return findings
