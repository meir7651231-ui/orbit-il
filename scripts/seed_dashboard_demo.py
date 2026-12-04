"""Extra demo state for the dashboard (package 6), on top of scripts/seed_demo.py.

    make seed                               # runs seed_demo.py and then this script
    python scripts/seed_dashboard_demo.py   # safe to run again: does nothing the second time

seed_demo.py writes three months of history as plain rows; with that alone most
"waiting for you" parts of the dashboard would be empty. This script adds, through the
real functions of packages 3-6 wherever one exists:

- an invoice file (clearly marked as a demo document) for every vendor expense;
- the bank lines matched by the real matcher, month close of the three months
  (the oldest is sent, the next waits for the owner's review, the last is blocked
  because the bank statement does not cover the whole month);
- a ticket waiting for the committee's approval with three quotes, and one that concerns
  the chair's own unit (so the screen shows why the chair cannot approve it);
- an expense waiting for approval and one approved expense waiting for a payment list;
- the debtor of unit 7 advanced to the day-60 warning letter that waits for approval;
- a resident who asked for a human (handoff queue), a failed scheduled job and a blocked
  debt-ladder step (owner's "errors and jobs" screen).

Everything is invented. Messages go to the mock outbox only.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select

import app.main  # noqa: F401  (loads every package, so hooks and jobs are registered)
from app.billing import bank_import, common, debt, expenses
from app.core import audit, documents, files, timeutil, webhooks
from app.core import models as m
from app.core.db import session_scope
from app.core.timeutil import local_today, period_of, utcnow
from app.dashboard import reports

DEMO_NAME = "הדקל 12"
MARK = "dashboard-demo"            # jobs.run_key that says this script already ran
EXTRA_VENDORS = [("שרברבות השרון", "+972501234780", 4.8), ("א.ב. אינסטלציה ומשאבות", "+972501234781", 4.1)]


def demo_invoice_pdf(building: m.Building, expense: m.Expense, vendor_name: str) -> bytes:
    vat = expenses.vat_part(expense.amount_agorot)
    body = (f"<h1>חשבונית מס {expense.invoice_number or expense.id}</h1>"
            f"<p><strong>מסמך לדוגמה (דמו). אינו חשבונית אמיתית.</strong></p>"
            f"<p>מאת: {vendor_name}<br>לכבוד: נציגות הבית המשותף, {building.address}, {building.city}<br>"
            f"תאריך: {timeutil.format_date(expense.invoice_date or local_today())}</p>"
            + common.html_table(["תיאור", "סכום (₪)"], [
                [expense.category, common.ils(expense.amount_agorot - vat)], ["מע\"מ 18%", common.ils(vat)],
                ["סך הכול לתשלום", common.ils(expense.amount_agorot)]]))
    return documents.html_to_pdf(body, title="חשבונית לדוגמה")


def add_invoice_files(db, building: m.Building) -> int:
    count = 0
    for expense in db.scalars(select(m.Expense).where(m.Expense.building_id == building.id).order_by(m.Expense.id)):
        if expense.invoice_file_path or expense.category in (common.CLEARING_FEE_CATEGORY, common.BANK_FEE_CATEGORY):
            continue
        vendor = db.get(m.Vendor, expense.vendor_id) if expense.vendor_id else None
        expense.invoice_file_path = files.get_storage().save(
            files.building_key(building.id, "invoices", f"demo-invoice-{expense.id}.pdf"),
            demo_invoice_pdf(building, expense, vendor.name if vendor else "חברת החשמל (דמו)"))
        count += 1
    return count


def close_months(db, building: m.Building, admin: m.Person) -> list[str]:
    notes = []
    matched = bank_import.auto_match(db, building.id)
    notes.append(f"bank lines matched by the real matcher: {len(matched.matched)}, still unmatched: {len(matched.unmatched)}")
    today = local_today()
    periods = [common.shift_period(period_of(today), -back) for back in (3, 2, 1)]
    for index, period in enumerate(periods):
        report = reports.close_month(db, building.id, period, notify_gaps=False)
        if index == 0 and report.status == m.ReportStatus.DRAFT and report.committee_pdf_path:
            reports.approve_and_send(db, report.id, admin.id)
        notes.append(f"month {period}: {report.status.value}")
    return notes


def add_tickets(db, building: m.Building, chair: m.Person) -> list[str]:
    from app.dispatch import tickets

    plumber = db.scalar(select(m.Vendor).where(m.Vendor.trade == m.Trade.PLUMBING).order_by(m.Vendor.id))
    extra = []
    for name, phone, rating in EXTRA_VENDORS:
        vendor = m.Vendor(name=name, trade=m.Trade.PLUMBING, phone_e164=phone, license_number="L-5200",
                          license_expiry=local_today() + timedelta(days=400), insurance_expiry=local_today() + timedelta(days=25),
                          price_list_json={"visit": 28_000, "hour": 20_000}, rating=rating, active=True)
        db.add(vendor)
        db.flush()
        db.add(m.BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=m.Trade.PLUMBING, is_default=False,
                                is_on_call=False))
        extra.append(vendor)
    reporter = db.scalar(select(m.Person).where(m.Person.full_name == "משה ביטון"))
    unit2 = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id, m.Unit.number == "2"))
    specs = [
        ("החלפת משאבת המים הראשית של הבניין: לחץ המים בקומות העליונות חלש מאוד", "חדר המשאבות", None, 3,
         [(plumber, 520_000, True, 6, "אחריות 24 חודשים על המשאבה"), (extra[0], 478_000, False, 4, "אחריות 12 חודשים"),
          (extra[1], 610_000, True, 9, "אחריות 36 חודשים")]),
        ("איטום הגג מעל דירה 2: רטיבות בתקרה אחרי הגשם", "גג, מעל דירה 2", unit2, 1,
         [(extra[0], 185_000, True, 5, "אחריות 5 שנים על האיטום")]),
    ]
    made = []
    for description, location, unit, wanted, offers in specs:
        opened = utcnow() - timedelta(days=4)
        ticket = m.Ticket(building_id=building.id, reporter_person_id=reporter.id if reporter else None, category="plumbing",
                          urgency=m.TicketUrgency.NORMAL, location=location, description=description,
                          status=m.TicketStatus.AWAITING_APPROVAL, estimated_agorot=offers[0][1], opened_at=opened)
        db.add(ticket)
        db.flush()
        tickets.add_event(db, ticket, "opened", {"source": "dashboard", **({"unit_id": unit.id} if unit else {})},
                          f"person:{reporter.id}" if reporter else "system", at=opened)
        tickets.add_event(db, ticket, "quotes_requested", {"wanted": wanted, "vendor_ids": [o[0].id for o in offers]},
                          at=opened + timedelta(hours=1))
        for vendor, amount, includes_vat, eta_days, warranty in offers:
            db.add(m.Quote(ticket_id=ticket.id, vendor_id=vendor.id, amount_agorot=amount, includes_vat=includes_vat,
                           eta_date=local_today() + timedelta(days=eta_days), warranty_text=warranty,
                           status=m.QuoteStatus.RECEIVED))
            tickets.add_event(db, ticket, "quote_received", {"vendor_id": vendor.id, "amount_agorot": amount},
                              f"vendor:{vendor.id}", at=opened + timedelta(hours=20))
        tickets.add_event(db, ticket, "awaiting_approval", {"from": "awaiting_quotes"}, at=opened + timedelta(days=1))
        tickets.add_event(db, ticket, "approval_requested", {"to_person_ids": [chair.id]}, at=opened + timedelta(days=1))
        made.append(f"ticket {ticket.id} awaiting approval ({len(offers)} quotes)")
    return made


def add_expenses(db, building: m.Building, treasurer: m.Person) -> list[str]:
    today = local_today()
    pending = expenses.record_expense(db, building.id, category="ביטוח מבנה", amount_agorot=412_000,
                                      invoice_number="POL-2291", invoice_date=today - timedelta(days=2))
    approved = expenses.record_expense(db, building.id, category="חשמל", amount_agorot=39_400,
                                       invoice_number=f"{period_of(today)}-EL", invoice_date=today - timedelta(days=1))
    expenses.approve_expense(db, approved.id, treasurer.id)
    return [f"expense {pending.id} pending approval", f"expense {approved.id} approved, waiting for a payment list"]


def advance_debtor(db, building: m.Building) -> list[str]:
    """Unit 7 with the real ladder: day 45 (personal handling), then the day-60 letter."""
    case = db.scalar(select(m.DebtCase).where(m.DebtCase.building_id == building.id, m.DebtCase.stage != m.DebtStage.CLOSED))
    if case is None:
        return ["no open debt case"]
    notes = []
    now = utcnow()
    for moment in (now - timedelta(days=16), now):
        with timeutil.frozen_time(moment):
            action = debt.advance_case(db, case, moment)
        if action is not None:
            notes.append(f"debt case {case.id}: {action.stage.value}")
    return notes or [f"debt case {case.id}: no step was due (stage {case.stage.value})"]


def add_owner_items(db, building: m.Building) -> list[str]:
    resident = db.scalar(select(m.Person).where(m.Person.full_name == "רונית פרץ"))
    notes = []
    if resident is not None and resident.phone_e164:
        webhooks.process_whatsapp_payload(db, {"messages": [{
            "from_phone": resident.phone_e164, "text": "אני רוצה לדבר עם נציג אנושי בבקשה, יש לי מחלוקת על החיוב",
            "media_path": None, "provider_message_id": f"{MARK}-handoff", "received_at": utcnow().isoformat()}]})
        notes.append("a resident asked for a human (handoff queue)")
    yesterday = timeutil.to_local(utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    db.add(m.Job(name="retry_failed_charges", run_key=f"retry_failed_charges:{yesterday}", status=m.JobStatus.FAILED,
                 started_at=utcnow() - timedelta(days=1), finished_at=utcnow() - timedelta(days=1),
                 error="RuntimeError: demo failure written by scripts/seed_dashboard_demo.py (press retry to run the job)"))
    unit20 = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id, m.Unit.number == "20"))
    audit.record(db, action="debt_ladder_error", entity="debt_cases", actor_name="job:debt_ladder",
                 after={"error": f"unit {unit20.id}: MissingFieldsError: demo entry written by scripts/seed_dashboard_demo.py"})
    notes.append("a failed job and a blocked debt-ladder step (owner's screen)")
    return notes


def main() -> int:
    with session_scope() as db, audit.actor("seed"):
        building = db.scalar(select(m.Building).where(m.Building.name == DEMO_NAME))
        if building is None:
            print("Demo building not found: run scripts/seed_demo.py first.")
            return 1
        if db.scalar(select(m.Job.id).where(m.Job.run_key == MARK)) is not None:
            print("Dashboard demo state already exists.")
            return 0
        members = {c.role: c.person for c in db.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id))}
        chair, treasurer = members[m.CommitteeRole.CHAIR], members[m.CommitteeRole.TREASURER]
        admin = db.scalar(select(m.Person).join(m.User, m.User.person_id == m.Person.id).where(m.User.role == m.UserRole.ADMIN))
        notes = [f"demo invoice files attached to {add_invoice_files(db, building)} expenses"]
        notes += close_months(db, building, admin)
        notes += add_tickets(db, building, chair)
        notes += add_expenses(db, building, treasurer)
        notes += advance_debtor(db, building)
        notes += add_owner_items(db, building)
        db.add(m.Job(name="dashboard_demo", run_key=MARK, status=m.JobStatus.DONE, started_at=utcnow(), finished_at=utcnow()))
    print("Dashboard demo state added:")
    for note in notes:
        print(f"  - {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
