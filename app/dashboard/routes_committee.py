"""Committee screens: /dashboard/{building_id}/...

Every route is created with auth.building_router(), so it carries {building_id} and is
covered by the isolation guarantee (tests/core/test_isolation.py): a committee member
of another building, an apartment owner and an anonymous caller never get in. The
company owner (admin) may open every building, but approvals stay with the committee.

The screens hold no business rules. Each action checks that the record belongs to the
building in the path (the functions of packages 3 and 5 that take only a record id do
not know who is asking) and then calls the existing function.
"""
from __future__ import annotations

import re
import threading
from datetime import date, timedelta

from fastapi import Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import bank_import, charges, common, debt, expenses, ledger, payments, receipts
from app.billing.common import BillingError
from app.core import api as core_api
from app.core import audit, documents, files
from app.core.auth import CurrentUser, building_router, get_current_user
from app.core.db import get_db
from app.core.models import (
    Agreement,
    AgreementType,
    AssemblyResolution,
    BankMatchStatus,
    BankTransaction,
    Building,
    Charge,
    CommitteeMember,
    DebtAction,
    DebtCase,
    DebtStage,
    Document,
    DocumentType,
    Expense,
    ExpenseStatus,
    MonthlyReport,
    Outbox,
    OutboxStatus,
    Payment,
    PaymentBatch,
    PaymentBatchStatus,
    Receipt,
    ReportStatus,
    Ticket,
    TicketStatus,
    Trade,
    Unit,
    Vendor,
)
from app.core.timeutil import format_datetime, local_today, period_of, to_local
from app.dashboard import alerts, home_board, reports, units_view, web
from app.dashboard.web import redirect, render
from app.dispatch import approvals, completion, emergency, quotes, sla, tickets, vendor_quality
from app.dispatch import jobs as dispatch_jobs

router = building_router("/dashboard", tags=["dashboard"])

ERRORS_HE = [
    ("must add up to the overdue debt", "סכום התשלומים בהסדר חייב להיות שווה בדיוק לחוב שבפיגור."),
    ("instalment dates must be in order", "מועדי התשלומים בהסדר חייבים להיות בסדר עולה ולא בעבר."),
    ("already has an active payment plan", "לתיק הזה כבר יש הסדר תשלומים פעיל."),
    ("has an active payment plan", "לתיק יש הסדר תשלומים פעיל, ולכן המכתב אינו נשלח."),
    ("no longer the current step", "המכתב הזה כבר אינו השלב הנוכחי של התיק."),
    ("the debt was paid", "החוב שולם בינתיים, והתיק נסגר."),
    ("no registered owner", "לדירה אין בעלים רשומים שאפשר למען אליהם את המכתב."),
    ("their own unit", alerts.OWN_UNIT),
    ("own unit", alerts.OWN_UNIT),
    ("to themselves", alerts.VENDOR_IS_YOU),
    ("have an interest", "יש לך עניין אישי בהוצאה הזאת, ולכן חבר נציגות אחר צריך לאשר אותה."),
    ("bank signatory", alerts.NOT_SIGNATORY),
    ("committee member", alerts.NOT_MEMBER),
    ("only an incoming transfer", "רק העברה נכנסת (זכות) אפשר לשייך לדירה."),
    ("already matched", "התנועה הזאת כבר זוהתה."),
    ("not waiting for approval", "הקריאה כבר אינה ממתינה לאישור."),
    ("no such quote", "ההצעה הזאת כבר אינה ממתינה לאישור."),
    ("must be approved before", "הוצאה צריכה אישור של חבר נציגות לפני התשלום."),
    ("already reversed", "התשלום הזה כבר בוטל."),
    ("already asked", "הספק הזה כבר קיבל בקשה להצעת מחיר."),
    ("not active or its licence", "הספק אינו פעיל, או שתוקף הרישיון או הביטוח שלו פג."),
]


def explain(exc: Exception) -> str:
    """A Hebrew sentence for an error raised by packages 3 and 5 (their messages are English)."""
    message = str(exc)
    if any("֐" <= ch <= "׿" for ch in message):
        return message
    for needle, text in ERRORS_HE:
        if needle in message:
            return text
    return f"הפעולה לא בוצעה. ({message})"


ACTION_ERRORS = (BillingError, approvals.ApprovalError, PermissionError, ValueError, LookupError)
LIST_PAGE = 40          # rows per page of the long lists (package 9; docs/wp6-handoff.md, open item 10)


def paginate(items: list, page_no: int | None, per_page: int) -> dict:
    from app.dashboard import masterdata

    return masterdata.paginate(items, page_no, per_page)


# ---- shared helpers -------------------------------------------------------------------------
def building_of(building_id: int, db: Session = Depends(get_db)) -> Building:
    building = db.get(Building, building_id)
    if building is None:                      # only the admin gets here: others were stopped with 403
        raise HTTPException(status_code=404, detail="הבניין לא נמצא")
    return building


def url(building_id: int, tail: str = "") -> str:
    return f"/dashboard/{building_id}{tail}"


def page(request: Request, template: str, user: CurrentUser, building: Building, db: Session, **context) -> HTMLResponse:
    return render(request, template, user=user, building=building, base=url(building.id), section="committee",
                  statement=alerts.statement_status(db, building.id), **context)


def pad_form(pad: str, error: str, **data: str) -> dict:
    """A form of a pull-out pad that was not accepted: which pad to reopen, the sentence that says
    why, and what the user typed (so nothing has to be typed again). The page is drawn again in
    the same answer, with status 422."""
    return {"pad": pad, "error": error, "data": data}


def lock(db: Session) -> None:
    """Before recording a payment or importing a statement: start a fresh transaction that
    holds the write lock, so receipt numbers are given one at a time (package 3 rule)."""
    db.rollback()
    common.write_lock(db)


def own(db: Session, model, record_id: int, building_id: int, what: str = "הרשומה"):
    """A record by id, only if it belongs to the building in the path (404 otherwise)."""
    row = db.get(model, record_id)
    if row is None or getattr(row, "building_id", None) != building_id:
        raise HTTPException(status_code=404, detail=f"{what} לא נמצאה בבניין הזה")
    return row


def unit_of(db: Session, unit_id: int, building_id: int) -> Unit:
    return own(db, Unit, unit_id, building_id, "הדירה")


def case_of(db: Session, case_id: int, building_id: int) -> DebtCase:
    return own(db, DebtCase, case_id, building_id, "תיק החוב")


MAX_TYPED_AGOROT = 1_000_000_000          # 10,000,000 ₪: more than that in one form field is a typing mistake


def parse_amount(text: str) -> int:
    """Shekels typed in a form -> agorot, more than zero. Only plain digits with an optional decimal
    point pass (common.to_agorot): "1e3", "1_000", "٣", "NaN" and "Infinity" are refused."""
    try:
        amount = common.to_agorot(text)
    except (BillingError, ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail="הסכום אינו תקין. יש להקליד מספר, למשל 350 או 350.50.") from exc
    if amount <= 0:
        raise HTTPException(status_code=422, detail="הסכום חייב להיות גדול מאפס.")
    if amount > MAX_TYPED_AGOROT:
        raise HTTPException(status_code=422, detail="הסכום גדול מדי. יש לבדוק את המספר שהוקלד.")
    return amount


def parse_date(text: str, what: str = "התאריך") -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{what} אינו תקין.") from exc


def same_day_in(day: date, months: int) -> date:
    """The same day of the month, `months` later (the 29th-31st fall back to the 28th)."""
    start = common.add_months(day, months)
    return start.replace(day=min(day.day, 28))


def unit_people_rows(db: Session, unit_id: int) -> list[dict]:
    unit = db.get(Unit, unit_id)
    today = local_today()
    rows = []
    for link in unit.unit_persons:
        if link.to_date is not None and link.to_date < today:
            continue
        rows.append({"name": link.person.full_name, "phone": link.person.phone_e164, "role": link.role.value,
                     "is_payer": link.is_payer, "person_id": link.person_id})
    return rows


def waiting_for_committee(db: Session, user: CurrentUser, building_id: int) -> dict:
    """Everything that waits for a committee decision in the building."""
    pending = approvals.pending(db, building_id)
    pending_expenses = expenses.pending_approval(db, building_id)
    letters = []
    for case in debt.open_cases(db, building_id):
        if case.stage != DebtStage.WARNING_LETTER:
            continue
        action = debt.last_action(db, case.id, DebtStage.WARNING_LETTER)
        if action is not None and action.approved_by_person_id is None:
            letters.append({"case": case, "action": action, "unit": db.get(Unit, case.unit_id)})
    batches = list(db.scalars(select(PaymentBatch).where(PaymentBatch.building_id == building_id,
                                                         PaymentBatch.status == PaymentBatchStatus.SENT_TO_COMMITTEE)))
    return {"tickets": pending["tickets"], "expenses": pending_expenses, "letters": letters, "batches": batches,
            "count": len(pending["tickets"]) + len(pending_expenses) + len(letters) + len(batches)}


# =============================================================================================
# Overview
# =============================================================================================
def home_context(db: Session, user: CurrentUser, building: Building) -> dict:
    """Everything the home screen shows: the figures of the building and the board built from them."""
    period = period_of(local_today())
    reconciliation = ledger.reconcile(db, building.id)
    collection = ledger.collection_status(db, building.id, period)
    previous = ledger.collection_status(db, building.id, common.shift_period(period, -1))
    if collection.charged_agorot == 0 and previous.charged_agorot > 0:
        # the month has no charges yet (a building that was just loaded): show the last charged month
        collection, previous = previous, ledger.collection_status(db, building.id, common.shift_period(period, -2))
    tickets_overview = sla.overview(db, building.id)
    waiting = waiting_for_committee(db, user, building.id)
    blocked = alerts.blocked_reports(db, building.id)
    ladder = alerts.ladder_errors(db, building_id=building.id)
    unmatched = len(bank_import.waiting_queue(db, building.id))
    committee = list(db.scalars(select(CommitteeMember).where(CommitteeMember.building_id == building.id)
                                .order_by(CommitteeMember.id)))
    statement = alerts.statement_status(db, building.id)
    home = home_board.build(db, building, url(building.id), reconciliation=reconciliation, collection=collection,
                            tickets=tickets_overview, waiting=waiting, statement=statement,
                            blocked_reports=blocked, ladder_errors=ladder, unmatched=unmatched, committee=committee)
    return dict(title="מבט על", period=period, reconciliation=reconciliation, collection=collection, previous=previous,
                tickets=tickets_overview, waiting=waiting, approver_block=alerts.approver_block(db, user, building.id),
                blocked_reports=blocked, ladder_errors=ladder, unmatched=unmatched, committee=committee, home=home)


@router.get("", response_class=HTMLResponse)
def overview(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
             db: Session = Depends(get_db)) -> HTMLResponse:
    response = page(request, "committee/overview.html", user, building, db, **home_context(db, user, building))
    if request.headers.get(home_board.REFRESH_HEADER):
        # A re-read of the page by a script shows no flash message, so it must not use up a message
        # that waits for the page the person is about to see (maybe in another tab).
        response.raw_headers = [(name, value) for name, value in response.raw_headers
                                if not (name == b"set-cookie" and value.startswith(web.FLASH_COOKIE.encode() + b"="))]
    return response


_BOARD_ONLY = web.env.from_string("{% block content %}{% endblock %}")     # the home screen without the frame around it


@router.get("/board", response_class=HTMLResponse)
def home_board_fragment(request: Request, building: Building = Depends(building_of),
                        user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """What the home screen asks for once a minute: the board, the keys and their cards, without the
    frame, the 3D model or a flash message. It is kept per building for a short while
    (home_board.cached), so a tab that only waits costs one cheap statement and, when nothing
    changed, an empty 304 answer."""
    variant = alerts.approver_block(db, user, building.id) or ""           # the one thing on the board that depends on the person

    def make() -> str:
        return web.env.get_template("committee/overview.html").render(
            request=request, user=user, building=building, base=url(building.id), section="committee", layout=_BOARD_ONLY,
            fragment=True, flash=None, csrf_field=web.CSRF_FIELD, csrf_token="", path=url(building.id),
            statement=alerts.statement_status(db, building.id), **home_context(db, user, building))

    html, etag, _ = home_board.cached(db, building.id, variant, make)
    headers = {"ETag": etag, "Cache-Control": "private, no-store"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return HTMLResponse(html, headers=headers)


_FLOOR_IN_TEXT = re.compile(r"קומה\s*(\d{1,2})")
_SYSTEM_OF_CATEGORY = {"plumbing": "water", "electric": "power", "elevator": "lift"}


@router.get("/model.json")
def building_model(building: Building = Depends(building_of), db: Session = Depends(get_db)) -> JSONResponse:
    """What the 3D view on the overview draws: the units by floor with their balances, and the open
    tickets with the system and place they belong to. Balances are for the committee only (plan 2.6),
    so the view is recorded like the units list."""
    units = []
    for unit, balance in ledger.unit_balances(db, building.id):
        if not unit.active:
            continue
        units.append({"id": unit.id, "number": unit.number, "floor": unit.floor if unit.floor is not None else 1,
                      "fee": web.ils(unit.monthly_fee_agorot), "balance": web.ils(abs(balance)),
                      "owes": balance > 0, "credit": balance < 0})
    faults = []
    for ticket in tickets.open_tickets(db, building.id):
        text = f"{ticket.location or ''} {ticket.description or ''}"
        floor = _FLOOR_IN_TEXT.search(text)
        faults.append({"id": ticket.id, "category": web.CATEGORY_HE.get(ticket.category, ticket.category),
                       "system": _SYSTEM_OF_CATEGORY.get(ticket.category, "other"),
                       "roof": "גג" in text, "floor": int(floor.group(1)) if floor else None,
                       "location": ticket.location or "", "summary": tickets.summary(ticket, 90),
                       "status": web.TICKET_STATUS_HE.get(ticket.status.value, ticket.status.value),
                       "waiting": ticket.status.value == "awaiting_approval",
                       "approved": web.ils(ticket.approved_agorot) if ticket.approved_agorot else None})
    audit.record(db, action="unit_balances_viewed", entity="buildings", entity_id=building.id, building_id=building.id)
    db.commit()
    return JSONResponse({"name": building.name, "has_elevator": bool(building.has_elevator),
                         "water_valve": building.main_water_valve_note or "", "units": units, "faults": faults},
                        headers={"Cache-Control": "private, no-store"})


# =============================================================================================
# Units and unit statements
# =============================================================================================
@router.get("/units", response_class=HTMLResponse)
def units_list(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
               db: Session = Depends(get_db)) -> HTMLResponse:
    today = local_today()
    rows = []
    for unit, balance in ledger.unit_balances(db, building.id):
        people = unit_people_rows(db, unit.id)
        rows.append({"unit": unit, "balance": balance, "overdue": debt.overdue_total(db, unit.id, today),
                     "owners": [p for p in people if p["role"] == "owner"],
                     "tenants": [p for p in people if p["role"] == "tenant"]})
    audit.record(db, action="unit_balances_viewed", entity="buildings", entity_id=building.id, building_id=building.id)
    db.commit()
    return page(request, "committee/units.html", user, building, db, title="דירות", rows=rows,
                lobby=units_view.lobby(rows), messages=units_view.waiting_messages(db, building.id, user),
                state_he=units_view.STATE_HE, plate=units_view.plate(building.address))


@router.get("/units/{unit_id}", response_class=HTMLResponse)
def unit_detail(request: Request, unit_id: int, building: Building = Depends(building_of),
                user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    unit = unit_of(db, unit_id, building.id)
    statement = ledger.unit_statement(db, unit.id)
    today = local_today()
    overdue = debt.overdue_total(db, unit.id, today)
    # the corridor and the building section show the lamp of every unit, so this view is recorded
    # like the units list as well
    floor = units_view.floor_view(db, building.id, unit, today)
    audit.record(db, action="unit_statement_viewed", entity="units", entity_id=unit.id, building_id=building.id)
    audit.record(db, action="unit_balances_viewed", entity="buildings", entity_id=building.id, building_id=building.id)
    db.commit()
    return page(request, "committee/unit.html", user, building, db, title=f"דירה {unit.number}", unit=unit,
                unit_statement=statement, people=unit_people_rows(db, unit.id),
                receipts=receipts.list_receipts(db, unit.id, limit=24), case=debt.open_case(db, unit.id),
                overdue=overdue, today=today, floor=floor, plate=units_view.plate(building.address),
                unit_state=units_view.state_of(statement.balance_agorot, overdue), state_he=units_view.STATE_HE,
                year=units_view.year_strip(db, unit.id, today),
                messages=[row for row in units_view.waiting_messages(db, building.id, user) if row["unit_id"] == unit.id])


@router.get("/units/{unit_id}/statement.{fmt}")
def unit_statement_file(unit_id: int, fmt: str, building: Building = Depends(building_of),
                        db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building.id)
    if fmt == "csv":
        data = ledger.unit_statement_csv(db, unit.id)
    elif fmt == "pdf":
        data = ledger.unit_statement_pdf(db, unit.id)
    else:
        raise HTTPException(status_code=404, detail="הקובץ לא נמצא")
    audit.record(db, action="unit_statement_downloaded", entity="units", entity_id=unit.id, building_id=building.id)
    db.commit()
    return web.bytes_response(data, f"karteset-dira-{unit.number}.{fmt}")


@router.get("/receipts/{receipt_id}.pdf")
def receipt_file(receipt_id: int, building: Building = Depends(building_of), db: Session = Depends(get_db)) -> Response:
    receipt = own(db, Receipt, receipt_id, building.id, "הקבלה")
    key = receipts.ensure_pdf(db, receipt)
    db.commit()
    return web.file_response(key, filename=f"kabala-{receipt.number:06d}.pdf", inline=True)


# =============================================================================================
# Charges and payments
# =============================================================================================
@router.get("/billing", response_class=HTMLResponse)
def billing(request: Request, period: str | None = None, cpage: int | None = Query(None, ge=1, le=100_000),
            ppage: int | None = Query(None, ge=1, le=100_000), building: Building = Depends(building_of),
            user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    return billing_page(request, building, user, db, period, cpage, ppage)


def _page_no(text: str) -> int | None:
    return int(text) if text.strip().isdigit() and 1 <= int(text) <= 100_000 else None


def billing_page(request: Request, building: Building, user: CurrentUser, db: Session, period: str | None = None,
                 cpage: int | None = None, ppage: int | None = None, form: dict | None = None, status: int = 200) -> HTMLResponse:
    """The billing screen. `form` is a pad that was not accepted (see pad_form)."""
    periods = sorted({p for p in db.scalars(select(Charge.period).where(Charge.building_id == building.id).distinct())
                      if common.PERIOD_RE.match(p or "")}, reverse=True)
    current = period_of(local_today())
    if period is None or not common.PERIOD_RE.match(period):
        period = current if current in periods or not periods else periods[0]
    if period not in periods:                 # a month with payments but no charges yet is still a month one can pick
        periods = sorted({*periods, period}, reverse=True)
    units = {u.id: u for u in charges.building_units(db, building.id)}
    charge_rows = []
    for charge in db.scalars(select(Charge).where(Charge.building_id == building.id, Charge.period == period)
                             .order_by(Charge.unit_id, Charge.id)):
        charge_rows.append({"charge": charge, "unit": units.get(charge.unit_id),
                            "paid": min(payments.charge_paid(db, charge.id), charge.amount_agorot) if charge.status.value != "cancelled" else 0})
    start, end = common.period_start(period), common.period_end(period)
    payment_rows = []
    for payment in db.scalars(select(Payment).where(Payment.building_id == building.id).order_by(Payment.received_at.desc(), Payment.id.desc())):
        day = to_local(payment.received_at).date()
        if not start <= day <= end:
            continue
        receipt = db.get(Receipt, payment.receipt_id) if payment.receipt_id else None
        payment_rows.append({"payment": payment, "unit": units.get(payment.unit_id), "receipt": receipt,
                             "reversed": payments.find_reversal(db, payment.id) is not None})
    return page(request, "committee/billing.html", user, building, db, title="חיובים ותשלומים", period=period,
                periods=periods, collection=ledger.collection_status(db, building.id, period),
                charges_pager=paginate(charge_rows, cpage, LIST_PAGE), payments_pager=paginate(payment_rows, ppage, LIST_PAGE),
                units=list(units.values()), today=local_today(),
                next_period=common.shift_period(current, 1), current_period=current, form=form, status=status)


@router.post("/billing/payments")
def record_manual_payment(request: Request, building_id: int, unit_id: int = Form(...), amount: str = Form(""),
                          method: str = Form(""), received_on: str = Form(""), back: str = Form(""), view: str = Form(""),
                          building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                          db: Session = Depends(get_db)) -> Response:
    """Cash or a cheque the committee deposited and reports, or a transfer it identified
    (plan obstacle 5). Calls payments.record_payment with source=manual. A form of the billing
    screen that is not accepted comes back open, with what was typed and the reason."""
    target = url(building_id, f"/units/{unit_id}" if back == "unit" else "/billing")

    def fail(message: str) -> Response:
        db.rollback()
        if back == "unit":                     # the form on the unit page: back to it with the reason, nothing recorded
            return redirect(target, err=message)
        return billing_page(request, building, user, db, view or None, status=422, form=pad_form(
            "payment", message, unit_id=str(unit_id), amount=amount, method=method, received_on=received_on))

    if method not in ("cash_reported", "cheque", "bank_transfer"):
        return fail("אמצעי התשלום אינו תקין.")
    try:
        agorot = parse_amount(amount)
        day = parse_date(received_on) if received_on.strip() else local_today()
    except HTTPException as exc:
        return fail(str(exc.detail))
    if day > local_today():
        return fail("תאריך התשלום אינו יכול להיות בעתיד.")
    lock(db)
    unit = unit_of(db, unit_id, building_id)
    try:
        from app.core.timeutil import local_to_utc, utcnow

        received_at = utcnow() if day == local_today() else local_to_utc(day, to_local(utcnow()).time().replace(microsecond=0))
        payment = payments.record_payment(db, building_id=building_id, unit_id=unit.id, amount_agorot=agorot, method=method,
                                          source="manual", received_at=received_at)
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    audit.record(db, action="manual_payment_recorded", entity="payments", entity_id=payment.id, building_id=building_id,
                 after={"unit_id": unit.id, "amount_agorot": agorot, "method": method})
    db.commit()
    if back != "unit":                 # show the month the payment belongs to, so the new line is on screen
        target = url(building_id, f"/billing?period={period_of(day)}")
    return redirect(target, ok=f"התשלום נרשם לדירה {unit.number}, והופקה קבלה.")


@router.post("/billing/payments/{payment_id}/reverse")
def reverse_payment(request: Request, building_id: int, payment_id: int, reason: str = Form(""), view: str = Form(""),
                    cpage: str = Form(""), ppage: str = Form(""), building: Building = Depends(building_of),
                    user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    target = url(building_id, f"/billing?period={view}" if common.PERIOD_RE.match(view) else "/billing")

    def fail(message: str) -> Response:
        db.rollback()
        return billing_page(request, building, user, db, view or None, _page_no(cpage), _page_no(ppage), status=422,
                            form=pad_form(f"reverse-{payment_id}", message, reason=reason))

    if not reason.strip():
        return fail("כדי לבטל תשלום צריך לכתוב סיבה (למשל: צ'ק חזר).")
    lock(db)
    own(db, Payment, payment_id, building_id, "התשלום")
    try:
        payments.reverse_payment(db, payment_id, reason.strip())
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    db.commit()
    return redirect(target, ok="התשלום בוטל. הקבלה נשארת במספור, והחיוב חזר להיות פתוח.")


@router.post("/billing/charges/{charge_id}/cancel")
def cancel_charge(request: Request, building_id: int, charge_id: int, reason: str = Form(""), cpage: str = Form(""),
                  ppage: str = Form(""), building: Building = Depends(building_of),
                  user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    charge = own(db, Charge, charge_id, building_id, "החיוב")
    period = charge.period
    target = url(building_id, f"/billing?period={period}")

    def fail(message: str) -> Response:
        db.rollback()
        return billing_page(request, building, user, db, period, _page_no(cpage), _page_no(ppage), status=422,
                            form=pad_form(f"cancel-{charge_id}", message, reason=reason))

    if not reason.strip():
        return fail("כדי לבטל חיוב צריך לכתוב סיבה.")
    try:
        charges.cancel_charge(db, charge.id, reason.strip())
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    db.commit()
    return redirect(target, ok="החיוב בוטל.")


@router.post("/billing/special-charge")
def special_charge(request: Request, building_id: int, description: str = Form(""), per_unit: str = Form(""),
                   period: str = Form(""), confirm: str = Form(""), view: str = Form(""),
                   building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    """A special charge the assembly approved, the same amount for every unit."""
    def fail(message: str) -> Response:
        db.rollback()
        return billing_page(request, building, user, db, view or None, status=422, form=pad_form(
            "special", message, description=description, per_unit=per_unit, period=period, confirm=confirm))

    if not description.strip():
        return fail("צריך לכתוב תיאור לחיוב המיוחד.")
    if confirm != "yes":
        return fail("חיוב מיוחד דורש החלטת אסיפה כללית. יש לסמן שההחלטה התקבלה.")
    try:
        agorot = parse_amount(per_unit)
    except HTTPException as exc:
        return fail(str(exc.detail))
    if not common.PERIOD_RE.match(period):
        return fail("צריך לבחור את חודש החיוב.")
    try:
        created = charges.create_special_charges(db, building_id, common.check_period(period), description.strip()[:200],
                                                 per_unit_agorot=agorot)
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    audit.record(db, action="special_charge_created", entity="buildings", entity_id=building_id, building_id=building_id,
                 after={"description": description.strip()[:200], "per_unit_agorot": agorot, "units": len(created)})
    db.commit()
    return redirect(url(building_id, f"/billing?period={period}"), ok="נוצר חיוב מיוחד לדירה אחת." if len(created) == 1 else f"נוצר חיוב מיוחד ל-{len(created)} דירות.")


# =============================================================================================
# Debtors (plan 4.6). Visible to the committee (and the company owner) only: plan 2.6.
# =============================================================================================
def action_delivery(db: Session, action: DebtAction) -> str:
    """What really happened to the messages of one debt action, from its delivery_proof and the
    outbox rows it names: "none" (nobody had a phone, nothing was queued), "failed", "waiting"
    (still queued), "sent", "partial" (some sent, some failed), or "recorded" (an older proof that names no outbox rows)."""
    proof = action.delivery_proof or ""
    if not proof or proof.startswith("undeliverable"):
        return "none"
    listed = re.search(r"whatsapp:outbox:([\d,]+)", proof)
    if listed is None:
        return "none" if proof.rstrip(";") in ("committee", "committee_list") else "recorded"
    ids = [int(part) for part in listed.group(1).split(",") if part]
    statuses = set(db.scalars(select(Outbox.status).where(Outbox.id.in_(ids))))
    lost = statuses & {OutboxStatus.FAILED, OutboxStatus.SUPPRESSED}
    if OutboxStatus.QUEUED in statuses:
        return "waiting"
    if OutboxStatus.SENT in statuses:
        return "partial" if lost else "sent"
    return "failed" if lost else "recorded"


def letter_reason(delivery: debt.LetterDelivery) -> str:
    """Why an approved warning letter did not reach the owner, in plain Hebrew (one sentence,
    no full stop). The provider's own error text is technical and is added as it was recorded."""
    if delivery.state == debt.QUEUED:
        when = f" הוא יישלח לא לפני {format_datetime(delivery.not_before)}" if delivery.not_before else ""
        tried = " ניסיון שליחה קודם נכשל, והמערכת תנסה שוב." if delivery.error else ""
        return ("המכתב עדיין ממתין בתור לשליחה בוואטסאפ (הודעות יוצאות רק בשעות המותרות)." + when + tried).rstrip(".")
    if delivery.state == debt.FAILED:
        return "שליחת המכתב בוואטסאפ נכשלה" + (f" (פירוט השגיאה: ⁦{delivery.error[:160]}⁩)" if delivery.error else "")   # an isolated LTR run
    if delivery.state == debt.REJECTED:
        return "המכתב נשלח, אבל וואטסאפ דיווח שהוא לא נמסר לבעל הדירה"
    if delivery.state == debt.NO_PHONE:
        return "לבעל הדירה אין מספר טלפון רשום, ולכן המכתב לא נשלח"
    return ""


def letter_hold_view(db: Session, case: DebtCase) -> dict | None:
    """Why the case waits at the warning letter although the letter was approved (the ladder
    does not go on to the claim file while the letter has not reached the owner)."""
    delivery = debt.letter_hold(db, case)
    if delivery is None:
        return None
    return {"state": delivery.state, "reason": letter_reason(delivery), "waiting": delivery.state == debt.QUEUED}


def case_view(db: Session, user: CurrentUser, case: DebtCase) -> dict:
    unit = db.get(Unit, case.unit_id)
    today = local_today()
    actions = debt.case_actions(db, case.id)
    letter = debt.last_action(db, case.id, DebtStage.WARNING_LETTER) if case.stage == DebtStage.WARNING_LETTER else None
    pending_letter = letter if letter is not None and letter.approved_by_person_id is None else None
    plan = debt.active_plan(db, case.id)
    contacts = list(db.scalars(select(audit.AuditLog).where(
        audit.AuditLog.action == "debt_contact", audit.AuditLog.entity == "debt_cases",
        audit.AuditLog.entity_id == case.id).order_by(audit.AuditLog.id.desc())))
    return {"case": case, "unit": unit, "people": unit_people_rows(db, unit.id), "actions": actions,
            "overdue": debt.overdue_total(db, unit.id, today),
            "days": (today - (to_local(case.opened_at).date() - timedelta(days=10))).days,
            "since": to_local(case.opened_at).date() - timedelta(days=10),
            "pending_letter": pending_letter, "plan": plan, "contacts": contacts,
            "hold": letter_hold_view(db, case),
            "broken_plan": debt.broken_plan(db, case.id) if plan is None else None,
            "delivery": {a.id: action_delivery(db, a) for a in actions},
            "block": alerts.unit_approval_block(db, user, case.building_id, unit.id),
            "names": alerts.person_names(db, {a.approved_by_person_id for a in actions} | {plan.approved_by_person_id if plan else None})}


@router.get("/debtors", response_class=HTMLResponse)
def debtors(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
            db: Session = Depends(get_db)) -> HTMLResponse:
    return debtors_page(request, building, user, db)


def debtors_page(request: Request, building: Building, user: CurrentUser, db: Session, form: dict | None = None,
                 status: int = 200) -> HTMLResponse:
    """The debtors screen. `form` is a sheet of a case that was not accepted (see pad_form): the page
    comes back with that sheet open, the reason beside it and what was typed, so nothing a person
    wrote about a debtor has to be kept in the browser."""
    cases = [case_view(db, user, case) for case in debt.open_cases(db, building.id)]
    with_case = {c["unit"].id for c in cases}
    others = [{"unit": unit, "overdue": overdue} for unit, overdue in ledger.overdue_by_unit(db, building.id)
              if unit.id not in with_case]
    audit.record(db, action="debtor_list_viewed", entity="buildings", entity_id=building.id, building_id=building.id)
    db.commit()
    return page(request, "committee/debtors.html", user, building, db, title="חייבים", cases=cases, others=others,
                total=ledger.total_debt(db, building.id), today=local_today(),
                ladder=[(stage.value, day) for stage, day in debt.STAGE_DAYS.items()],
                days_to_pay=debt.WARNING_LETTER_DAYS_TO_PAY,
                first_instalment=(local_today() + timedelta(days=7)).isoformat(), form=form, status=status)


@router.post("/debtors/letters/{action_id}/approve")
def approve_letter(building_id: int, action_id: int, user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    """Acceptance criterion 8: approving a warning letter from the screen updates the
    records and is written to audit_log (debt.approve_warning_letter does both)."""
    target = url(building_id, "/debtors")
    action = db.get(DebtAction, action_id)
    case = db.get(DebtCase, action.debt_case_id) if action is not None else None
    if case is None or case.building_id != building_id:
        raise HTTPException(status_code=404, detail="המכתב לא נמצא בבניין הזה")
    block = alerts.unit_approval_block(db, user, building_id, case.unit_id)
    if block:
        return redirect(target, err=block)
    try:
        approved = debt.approve_warning_letter(db, action.id, user.person_id)
        delivery = debt.letter_delivery(db, case, approved)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    db.commit()
    registered = "נא לשלוח אותו גם בדואר רשום ולהעלות את אישור המסירה בדף המסמכים."
    if delivery.delivered:
        return redirect(target, ok=f"המכתב אושר ונשלח לבעל הדירה בוואטסאפ. {registered}")
    if delivery.state == debt.QUEUED:
        return redirect(target, ok=f"המכתב אושר, אבל עוד לא נשלח: {letter_reason(delivery)}. {registered}")
    return redirect(target, err=f"המכתב אושר אבל לא נשלח לבעל הדירה: {letter_reason(delivery)}. "
                                "התיק לא יתקדם לתיק תביעה עד שהמכתב יימסר: שלחו אותו בדואר רשום "
                                "והעלו את אישור המסירה בדף המסמכים.")


@router.post("/debtors/{case_id}/plan")
def create_plan(request: Request, building_id: int, case_id: int, installments: str = Form(""), first_date: str = Form(""),
                building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> Response:
    """A payment plan of equal monthly instalments over the unit's overdue debt. A form that is not
    accepted comes back open on the same page (422), with the reason and what was typed."""
    target = url(building_id, "/debtors")
    case = case_of(db, case_id, building_id)

    def fail(message: str) -> Response:
        db.rollback()
        return debtors_page(request, building, user, db, status=422, form=pad_form(
            f"plan-{case_id}", message, installments=installments[:10], first_date=first_date[:20]))

    block = alerts.unit_approval_block(db, user, building_id, case.unit_id)
    if block:
        return redirect(target, err=block)
    count = int(installments) if installments.strip().isascii() and installments.strip().isdigit() else 0
    if not 1 <= count <= 24:
        return fail("מספר התשלומים צריך להיות בין 1 ל-24.")
    try:
        first = parse_date(first_date, "מועד התשלום הראשון")
    except HTTPException as exc:
        return fail(str(exc.detail))
    total = debt.overdue_total(db, case.unit_id, local_today())
    if total <= 0:
        return redirect(target, err="לדירה אין חוב בפיגור.")
    amounts = common.split_by_weights(total, {i: 1 for i in range(count)})
    plan_rows = [{"due_date": same_day_in(first, i).isoformat(), "amount_agorot": amounts[i]} for i in range(count)]
    try:
        debt.create_payment_plan(db, case.id, plan_rows, user.person_id)
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    db.commit()
    return redirect(target, ok="הסדר התשלומים נרשם. הטיפול בחוב מוקפא כל עוד ההסדר מקוים.")


@router.post("/debtors/{case_id}/contact")
def record_contact(request: Request, building_id: int, case_id: int, note: str = Form(""), channel: str = Form("phone"),
                   building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/debtors")
    case = case_of(db, case_id, building_id)
    if not note.strip():
        return debtors_page(request, building, user, db, status=422, form=pad_form(
            f"contact-{case_id}", "צריך לכתוב מה סוכם בשיחה.", note="", channel=channel[:20]))
    debt.record_contact(db, case.id, user.person_id, note.strip()[:1000], channel if channel in ("phone", "meeting", "whatsapp") else "phone")
    db.commit()
    return redirect(target, ok="השיחה נרשמה בתיק.")


@router.post("/debtors/{case_id}/claim-file")
def claim_file_download(building_id: int, case_id: int, user: CurrentUser = Depends(get_current_user),
                        db: Session = Depends(get_db)) -> Response:
    case = case_of(db, case_id, building_id)
    try:
        built = debt.build_claim_file(db, case.id)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(url(building_id, "/debtors"), err=explain(exc))
    db.commit()
    return web.bytes_response(built.zip_bytes, f"tik-tvia-dira-{db.get(Unit, case.unit_id).number}.zip")


@router.get("/debtors/actions/{action_id}/document")
def debt_document(building_id: int, action_id: int, db: Session = Depends(get_db)) -> Response:
    action = db.get(DebtAction, action_id)
    case = db.get(DebtCase, action.debt_case_id) if action is not None else None
    if case is None or case.building_id != building_id or not action.document_file_path:
        raise HTTPException(status_code=404, detail="המסמך לא נמצא בבניין הזה")
    audit.record(db, action="debt_document_downloaded", entity="debt_actions", entity_id=action.id, building_id=building_id)
    db.commit()
    return web.file_response(action.document_file_path, inline=True)


# =============================================================================================
# Tickets (plan 4.4)
# =============================================================================================
def ticket_of(db: Session, ticket_id: int, building_id: int) -> Ticket:
    return own(db, Ticket, ticket_id, building_id, "הקריאה")


WEEKDAY_HE = ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון")       # date.weekday(): Monday is 0


def visit_planner(rows: list[dict], today: date | None = None) -> list[dict]:
    """The scheduled visits of the open tickets (rows of sla.overview), grouped by local day for the
    wall planner. Today always comes first in its place, also when nobody is due; a visit whose time
    has passed while the ticket is still open stays, on its own day, marked `past`."""
    today = today or local_today()
    days: dict[date, list[dict]] = {today: []}
    for row in rows:
        if row["scheduled_for"] is None:
            continue
        at = to_local(row["scheduled_for"])
        days.setdefault(at.date(), []).append({**row, "time": f"{at:%H:%M}", "at": at})
    return [{"date": day, "weekday": WEEKDAY_HE[day.weekday()], "is_today": day == today, "past": day < today,
             "visits": sorted(days[day], key=lambda v: (v["at"], v["ticket_id"]))} for day in sorted(days)]


FAILED_SUBMIT = 422      # a form of the calls screens that was refused: the same page again, with the reason and what was typed


def tickets_wall(request: Request, building: Building, user: CurrentUser, db: Session, *, form: dict | None = None,
                 form_error: str | None = None) -> HTMLResponse:
    """The wall of tickets. After a refused new-ticket form it is shown again (422) with the reason
    above the form and every field as the person filled it, so nothing has to be typed twice."""
    closed = list(db.scalars(select(Ticket).where(Ticket.building_id == building.id, Ticket.status.in_(tickets.FINAL),
                                                  Ticket.parent_ticket_id.is_(None))
                             .order_by(Ticket.id.desc()).limit(30)))
    overview = sla.overview(db, building.id)
    return page(request, "committee/tickets.html", user, building, db, title="קריאות שירות",
                status=FAILED_SUBMIT if form_error else 200, form=form or {}, form_error=form_error,
                overview=overview, closed=closed, today=local_today(), planner=visit_planner(overview["tickets"]),
                vendors=alerts.vendor_names(db, {t.assigned_vendor_id for t in closed}),
                units=charges.building_units(db, building.id), trades=[t.value for t in Trade])


@router.get("/tickets", response_class=HTMLResponse)
def tickets_list(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                 db: Session = Depends(get_db)) -> HTMLResponse:
    return tickets_wall(request, building, user, db)


@router.post("/tickets")
def open_ticket(request: Request, building_id: int, category: str = Form(""), description: str = Form(""),
                location: str = Form(""), urgency: str = Form("normal"), unit_id: str = Form(""), estimate: str = Form(""),
                building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> Response:
    """A committee member opens a ticket (also on behalf of a resident: plan obstacle 5)."""
    typed = {"category": category, "description": description[:2000], "location": location[:300], "urgency": urgency,
             "unit_id": unit_id.strip(), "estimate": estimate[:40]}

    def refused(reason: str) -> Response:
        db.rollback()
        return tickets_wall(request, building, user, db, form=typed, form_error=reason)

    if category not in {t.value for t in Trade} or urgency not in ("normal", "urgent"):
        return refused("הקטגוריה או הדחיפות אינן תקינות.")
    if len(description.strip()) < 5:
        return refused("צריך תיאור קצר של התקלה (לפחות 5 תווים).")
    unit = unit_of(db, int(unit_id), building_id) if unit_id.strip().isdigit() else None
    try:
        estimate_agorot = parse_amount(estimate) if estimate.strip() else None
    except HTTPException as exc:                                          # not a number: say so beside the form
        return refused(f"אומדן העלות: {exc.detail}")
    try:
        ticket = dispatch_jobs.open_ticket(
            db, building_id, category=category, description=description.strip()[:2000], location=location.strip()[:300] or None,
            urgency=urgency, reporter_person_id=user.person_id, unit_id=unit.id if unit else None,
            estimate_agorot=estimate_agorot)
    except ACTION_ERRORS as exc:
        return refused(explain(exc))
    db.commit()
    return redirect(url(building_id, f"/tickets/{ticket.id}"), ok=f"קריאה מספר {ticket.id} נפתחה.")


# The reason an event carries is free Hebrew text when a person wrote it (a cancellation) and an internal
# code when the system wrote it. The ticket's log shows the text, the Hebrew of a known code, and nothing
# for a code it does not know: never the code itself.
EVENT_REASON_HE = {
    "approval_rejected": "הנציגות דחתה את הבקשה", "approval_timeout": "הנציגות לא ענתה לבקשת האישור בזמן",
    "no_quotes": "לא התקבלה אף הצעת מחיר", "no_approver": "אין בנציגות מי שמוסמך לאשר",
    "vendor_declined": "בעל המקצוע מסר שלא יוכל לבצע", "vendor_silent": "בעל המקצוע לא ענה",
    "sla": "עבר יעד הטיפול", "emergency_unanswered": "אף כונן לא אישר הגעה", "emergency_no_on_call": "אין כונן זמין לתחום הזה",
    "timeout": "לא ענה בזמן", "declined": "מסר שלא יגיש הצעה", "closed_other_chosen": "נבחרה הצעה אחרת",
    "inactive": "בעל המקצוע אינו פעיל", "no_phone": "אין לו מספר טלפון", "shabbat_or_holiday": "לא עובד בשבת ובחג",
    "license_expired": "הרישיון שלו פג", "insurance_expired": "הביטוח שלו פג", "merged": "אוחדה עם קריאה אחרת",
}


def event_reason(value) -> str:
    text = str(value or "").strip()
    if text and all(ch.isascii() and (ch.isalnum() or ch in "_-:.") for ch in text):
        return EVENT_REASON_HE.get(text, "")
    return text


def ticket_order(request: Request, ticket_id: int, building: Building, user: CurrentUser, db: Session, *,
                 failed: dict | None = None) -> HTMLResponse:
    """The full work order of one ticket. `failed` = {"action", "error", "form"} shows it again (422)
    after one of its forms was refused: the reason beside that form, with what the person typed."""
    ticket = ticket_of(db, ticket_id, building.id)
    view = tickets.view(db, ticket.id, building.id)
    comparison = quotes.comparison(db, ticket.id) if quotes.of_ticket(db, ticket.id) else None
    blocks = {}
    if comparison:
        for row in comparison["rows"]:
            blocks[row["quote_id"]] = alerts.spending_approval_block(db, user, building.id, ticket, row["vendor_id"])
    expense = completion.expense_of(db, ticket)
    state = emergency.state(db, ticket.id) if ticket.urgency.value == "emergency" else None
    people_ids = {view["approved_by_person_id"]}
    for event in view["timeline"]:
        if event["actor"].startswith("person:"):
            people_ids.add(int(event["actor"].split(":")[1]))
    return page(request, "committee/ticket.html", user, building, db, title=f"קריאה {ticket.id}", ticket=view,
                status=FAILED_SUBMIT if failed else 200, failed=failed or {}, event_reason=event_reason, comparison=comparison, blocks=blocks, expense=expense,
                awaiting=view["stage"] == TicketStatus.AWAITING_APPROVAL.value and view["status"] not in ("closed", "cancelled"),
                approver_block=alerts.approver_block(db, user, building.id),
                emergency=state, em_vendors=alerts.vendor_names(db, {d["vendor_id"] for d in state["dispatches"]}) if state else {},
                names=alerts.person_names(db, people_ids),
                vendor_names=alerts.vendor_names(db, {int(e["actor"].split(":")[1]) for e in view["timeline"]
                                                      if e["actor"].startswith("vendor:")}),
                has_comparison_pdf=tickets.last_event(db, ticket.id, "comparison_pdf") is not None,
                is_final=ticket.status in tickets.FINAL)


@router.get("/tickets/{ticket_id}", response_class=HTMLResponse)
def ticket_detail(request: Request, ticket_id: int, building: Building = Depends(building_of),
                  user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    return ticket_order(request, ticket_id, building, user, db)


def refused_on_ticket(request: Request, ticket_id: int, building: Building, user: CurrentUser, db: Session, action: str,
                      exc: Exception, form: dict) -> HTMLResponse:
    """A ticket action the rules refused: nothing was written; the order comes back with the reason."""
    db.rollback()
    return ticket_order(request, ticket_id, building, user, db,
                        failed={"action": action, "error": explain(exc), "form": form})


@router.post("/tickets/{ticket_id}/approve")
def approve_quote(request: Request, building_id: int, ticket_id: int, quote_id: int = Form(...), note: str = Form(""),
                  building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> Response:
    """Acceptance criterion 8: approving a quote from the screen (approvals.approve updates
    the ticket and the quote, sends the work order and writes audit_log)."""
    target = url(building_id, f"/tickets/{ticket_id}")
    ticket = ticket_of(db, ticket_id, building_id)
    quote = db.get(quotes.Quote, quote_id)
    if quote is None or quote.ticket_id != ticket.id:
        raise HTTPException(status_code=404, detail="ההצעה לא נמצאה בקריאה הזאת")
    block = alerts.spending_approval_block(db, user, building_id, ticket, quote.vendor_id)
    if block:
        return redirect(target, err=block)
    try:
        approvals.approve(db, ticket.id, user.person_id, quote_id=quote.id, note=note.strip())
    except ACTION_ERRORS as exc:
        return refused_on_ticket(request, ticket_id, building, user, db, "approve", exc,
                                 {"quote_id": str(quote.id), "note": note[:300]})
    db.commit()
    return redirect(target, ok="ההצעה אושרה, והזמנת העבודה נשלחה לבעל המקצוע.")


@router.post("/tickets/{ticket_id}/reject")
def reject_quotes(request: Request, building_id: int, ticket_id: int, note: str = Form(""),
                  building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> Response:
    target = url(building_id, f"/tickets/{ticket_id}")
    ticket = ticket_of(db, ticket_id, building_id)
    block = alerts.approver_block(db, user, building_id)
    if block:
        return redirect(target, err=block)
    try:
        approvals.reject(db, ticket.id, user.person_id, note.strip())
    except ACTION_ERRORS as exc:
        return refused_on_ticket(request, ticket_id, building, user, db, "reject", exc, {"note": note[:2000]})
    db.commit()
    return redirect(target, ok="הבקשה נדחתה. הקריאה הועברה למנהל החברה להמשך טיפול.")


@router.post("/tickets/{ticket_id}/cancel")
def cancel_ticket(request: Request, building_id: int, ticket_id: int, reason: str = Form(""),
                  building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> Response:
    target = url(building_id, f"/tickets/{ticket_id}")
    ticket = ticket_of(db, ticket_id, building_id)
    try:
        if not reason.strip():
            raise ValueError("כדי לבטל קריאה צריך לכתוב סיבה.")
        dispatch_jobs.cancel_ticket(db, ticket.id, user.person_id, reason.strip()[:500])
    except ACTION_ERRORS as exc:
        return refused_on_ticket(request, ticket_id, building, user, db, "cancel", exc, {"reason": reason[:500]})
    db.commit()
    return redirect(target, ok="הקריאה בוטלה, ומי שנוגע בדבר קיבל הודעה.")


@router.post("/tickets/{ticket_id}/verify")
def verify_ticket(request: Request, building_id: int, ticket_id: int, building: Building = Depends(building_of),
                  user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """A committee member confirms that the work was done (instead of waiting for the reporter)."""
    target = url(building_id, f"/tickets/{ticket_id}")
    ticket = ticket_of(db, ticket_id, building_id)
    try:
        if tickets.stage(db, ticket) != TicketStatus.DONE_BY_VENDOR:      # completion.verify would quietly do nothing
            raise ValueError("הקריאה לא ממתינה עכשיו לאישור שהתקלה טופלה.")
        completion.verify(db, ticket, how="committee", actor=user.actor)
    except ACTION_ERRORS as exc:
        return refused_on_ticket(request, ticket_id, building, user, db, "verify", exc, {})
    db.commit()
    return redirect(target, ok="נרשם שהתקלה טופלה.")


@router.get("/tickets/{ticket_id}/comparison.pdf")
def comparison_file(building_id: int, ticket_id: int, db: Session = Depends(get_db)) -> Response:
    ticket = ticket_of(db, ticket_id, building_id)
    event = tickets.last_event(db, ticket.id, "comparison_pdf")
    key = (event.data_json or {}).get("file_path") if event else None
    if not key:
        raise HTTPException(status_code=404, detail="לקריאה הזאת אין השוואת הצעות")
    return web.file_response(key, filename=f"hashvaat-hatzaot-{ticket.id}.pdf", inline=True)


# =============================================================================================
# Expenses and invoices
# =============================================================================================
@router.get("/expenses", response_class=HTMLResponse)
def expenses_list(request: Request, page_no: int | None = Query(None, alias="page", ge=1, le=100_000),
                  building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> HTMLResponse:
    return expenses_page(request, building, user, db, page_no)


def expenses_page(request: Request, building: Building, user: CurrentUser, db: Session, page_no: int | None = None,
                  form: dict | None = None, status: int = 200) -> HTMLResponse:
    """The expense book. `form` is the voucher that was not accepted (see pad_form)."""
    rows = []
    all_expenses = list(db.scalars(select(Expense).where(Expense.building_id == building.id).order_by(Expense.id.desc()).limit(300)))
    vendor_names = alerts.vendor_names(db, {e.vendor_id for e in all_expenses})
    names = alerts.person_names(db, {e.approved_by_person_id for e in all_expenses})
    for expense in all_expenses:
        block = None
        if expense.status == ExpenseStatus.PENDING_APPROVAL:
            ticket = db.get(Ticket, expense.ticket_id) if expense.ticket_id else None
            block = alerts.spending_approval_block(db, user, building.id, ticket, expense.vendor_id)
        rows.append({"expense": expense, "vendor": vendor_names.get(expense.vendor_id), "block": block,
                     "approved_by": names.get(expense.approved_by_person_id), "has_invoice": expenses.has_invoice(expense)})
    vendors = [link.vendor for link in db.scalars(select(vendor_quality.BuildingVendor).where(
        vendor_quality.BuildingVendor.building_id == building.id))]
    # an expense that waits for approval is never hidden on a later page
    rows.sort(key=lambda r: r["expense"].status != ExpenseStatus.PENDING_APPROVAL)
    # the figures beside the page title: what waits for a signature, and what has no invoice yet
    waiting = [r["expense"] for r in rows if r["expense"].status == ExpenseStatus.PENDING_APPROVAL]
    summary = {"pending": len(waiting), "pending_agorot": sum(e.amount_agorot for e in waiting),
               "no_invoice": sum(1 for r in rows if not r["has_invoice"])}
    return page(request, "committee/expenses.html", user, building, db, title="הוצאות וחשבוניות",
                pager=paginate(rows, page_no, LIST_PAGE), vendors=vendors, today=local_today(), summary=summary,
                form=form, status=status)


@router.post("/expenses")
async def record_expense(request: Request, building_id: int, category: str = Form(""), amount: str = Form(""),
                         vendor_id: str = Form(""), invoice_number: str = Form(""), invoice_date: str = Form(""),
                         file: UploadFile | None = File(None), building: Building = Depends(building_of),
                         user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """An expense that did not come from a ticket (electricity, insurance...). It waits for
    a committee member's approval like every other expense. A voucher that is not accepted comes
    back open with what was typed; only the file has to be chosen again (a browser never refills it)."""
    target = url(building_id, "/expenses")
    sent_file = file is not None and bool(file.filename)

    def fail(message: str) -> Response:
        db.rollback()
        if sent_file:
            message += " את קובץ החשבונית צריך לבחור שוב."
        return expenses_page(request, building, user, db, status=422, form=pad_form(
            "expense", message, category=category, amount=amount, vendor_id=vendor_id, invoice_number=invoice_number,
            invoice_date=invoice_date))

    if not category.strip():
        return fail("צריך לבחור או לכתוב קטגוריה.")
    vendor = None
    try:
        agorot = parse_amount(amount)
        day = parse_date(invoice_date, "תאריך החשבונית") if invoice_date.strip() else local_today()
        data = await core_api._read_upload(file, files.ALLOWED_UPLOAD_SUFFIXES) if sent_file else None
    except HTTPException as exc:
        return fail(str(exc.detail).rstrip(".") + ".")
    if vendor_id.strip().isdigit():
        link = db.scalar(select(vendor_quality.BuildingVendor).where(
            vendor_quality.BuildingVendor.building_id == building_id,
            vendor_quality.BuildingVendor.vendor_id == int(vendor_id)))
        if link is None:
            return fail("הספק אינו ברשימת הספקים של הבניין.")
        vendor = link.vendor
    if not invoice_number.strip() and data is None:
        return fail("הוצאה נרשמת רק עם חשבונית: מספר חשבונית או קובץ.")
    # the file is stored only once everything else was accepted, so a refused voucher leaves no file behind
    key = files.get_storage().save(files.building_key(building_id, "invoices", file.filename), data) if data is not None else None
    try:
        expense = expenses.record_expense(
            db, building_id, category=category.strip(), amount_agorot=agorot, vendor_id=vendor.id if vendor else None,
            invoice_number=invoice_number.strip()[:60] or None, invoice_file_path=key,
            invoice_date=day)
    except ACTION_ERRORS as exc:
        return fail(explain(exc))
    db.commit()
    return redirect(target, ok=f"הוצאה מספר {expense.id} נרשמה וממתינה לאישור חבר נציגות.")


@router.post("/expenses/{expense_id}/approve")
def approve_expense(building_id: int, expense_id: int, back: str = Form(""), user: CurrentUser = Depends(get_current_user),
                    db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "" if back == "overview" else "/expenses")
    expense = own(db, Expense, expense_id, building_id, "ההוצאה")
    ticket = db.get(Ticket, expense.ticket_id) if expense.ticket_id else None
    block = alerts.spending_approval_block(db, user, building_id, ticket, expense.vendor_id)
    if block:
        return redirect(target, err=block)
    try:
        approvals.approve_expense(db, expense.id, user.person_id)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    audit.record(db, action="expense_approved", entity="expenses", entity_id=expense.id, building_id=building_id,
                 after={"amount_agorot": expense.amount_agorot})
    db.commit()
    return redirect(target, ok="ההוצאה אושרה ותיכנס לרשימת התשלומים הבאה.")


@router.get("/expenses/{expense_id}/invoice")
def expense_invoice(building_id: int, expense_id: int, db: Session = Depends(get_db)) -> Response:
    """The link of every expense line in the monthly report (acceptance criterion 7)."""
    expense = own(db, Expense, expense_id, building_id, "ההוצאה")
    data, filename = reports.expense_voucher(db, expense)
    return web.bytes_response(data, filename, inline=True)


# =============================================================================================
# Payment lists (plan 4.4 step 10): no scheduled job creates them, so the screen does
# =============================================================================================
@router.get("/payment-batches", response_class=HTMLResponse)
def payment_batches(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                    db: Session = Depends(get_db)) -> HTMLResponse:
    approved = list(db.scalars(select(Expense).where(Expense.building_id == building.id,
                                                     Expense.status == ExpenseStatus.APPROVED).order_by(Expense.id)))
    batches = list(db.scalars(select(PaymentBatch).where(PaymentBatch.building_id == building.id).order_by(PaymentBatch.id.desc())))
    return page(request, "committee/batches.html", user, building, db, title="רשימת תשלומים לביצוע",
                ready=[e for e in approved if expenses.has_invoice(e)], missing=[e for e in approved if not expenses.has_invoice(e)],
                batches=batches, vendors=alerts.vendor_names(db, {e.vendor_id for e in approved}),
                names=alerts.person_names(db, {b.executed_by_person_id for b in batches}),
                signatory_block=alerts.signatory_block(db, user, building.id),
                pending=len(expenses.pending_approval(db, building.id)))


@router.post("/payment-batches")
def create_batch(building_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/payment-batches")
    try:
        batch = expenses.create_payment_batch(db, building_id)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    if batch is None:
        return redirect(target, err="אין הוצאות מאושרות עם חשבונית שממתינות לתשלום.")
    audit.record(db, action="payment_batch_created", entity="payment_batches", entity_id=batch.id, building_id=building_id,
                 after={"total_agorot": batch.total_agorot, "items": len(batch.items_json or [])})
    db.commit()
    return redirect(target, ok="רשימת התשלומים נוצרה ונשלחה למורשי החתימה בוואטסאפ.")


@router.post("/payment-batches/{batch_id}/executed")
def batch_executed(building_id: int, batch_id: int, user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/payment-batches")
    batch = own(db, PaymentBatch, batch_id, building_id, "רשימת התשלומים")
    block = alerts.signatory_block(db, user, building_id)
    if block:
        return redirect(target, err=block)
    try:
        expenses.mark_batch_executed(db, batch.id, user.person_id)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    db.commit()
    return redirect(target, ok="נרשם שההעברות בוצעו. ההוצאות סומנו כמשולמות.")


# =============================================================================================
# Bank statement: upload and manual identification (plan 4.2 step 5, obstacle 3)
# =============================================================================================
BANK_VIEW_MONTHS = 3            # the bank screen shows the month of the last line and the two before it
BANK_SPENDING_GROUPS = 5        # "where the money went": the largest payees, the rest as one group
_MONTHS_HE = ("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר")


def bank_view(db: Session, building_id: int) -> dict:
    """What the bank screen draws, all of it from the bank lines the building holds: the lines of the
    last months (newest first, grouped by month) with the computed balance after each one, what came
    in and what went out in that time, and who the money that went out was paid to.

    The screen follows the reconciliation (`ledger.reconcile`) in two things, so that no two figures
    on it disagree. A line dated after today is not there yet: it is left out of everything and only
    counted (`future`). A line marked as not belonging to the books is a bank movement like any other
    (it is in the balance, the sums and the list), but it is not identified: it is counted on its own
    (`ignored`) and it is not part of "where the money went"."""
    today = local_today()
    every = list(db.scalars(select(BankTransaction).where(BankTransaction.building_id == building_id)
                            .order_by(BankTransaction.value_date, BankTransaction.id)))
    lines = [line for line in every if line.value_date <= today]
    view: dict = {"months": [], "rows": 0, "start": None, "end": None, "in_agorot": 0, "out_agorot": 0, "in_count": 0,
                  "out_count": 0, "net_agorot": 0, "identified": 0, "waiting": 0, "ignored": 0, "spending": [],
                  "spending_agorot": 0, "ignored_out_agorot": 0, "ignored_out_count": 0, "last_month": None,
                  "future": len(every) - len(lines),
                  "all_waiting": sum(1 for line in lines if line.match_status == BankMatchStatus.UNMATCHED),
                  "all_ignored": sum(1 for line in lines if line.match_status == BankMatchStatus.IGNORED)}
    if not lines:
        return view
    last = lines[-1].value_date
    first_month = last.month - (BANK_VIEW_MONTHS - 1)
    start = date(last.year - (1 if first_month < 1 else 0), first_month + (12 if first_month < 1 else 0), 1)
    running = ledger.bank_opening_balance(db, building_id)
    shown: list[tuple[BankTransaction, int]] = []
    for line in lines:
        running += line.amount_agorot
        if line.value_date >= start:
            shown.append((line, running))

    expense_ids = {line.matched_expense_id for line, _ in shown if line.matched_expense_id is not None}
    expense_by_id = ({e.id: e for e in db.scalars(select(Expense).where(Expense.id.in_(expense_ids)))}
                     if expense_ids else {})
    vendors = alerts.vendor_names(db, {e.vendor_id for e in expense_by_id.values()})

    def paid_to(line: BankTransaction) -> str:
        expense = expense_by_id.get(line.matched_expense_id)
        if expense is not None:
            return vendors.get(expense.vendor_id) or web.CATEGORY_HE.get(expense.category, expense.category)
        return (line.description or "").strip() or "בלי תיאור"

    months: dict[str, dict] = {}
    spent: dict[str, int] = {}
    for line, balance in reversed(shown):
        key = f"{line.value_date.year:04d}-{line.value_date.month:02d}"
        month = months.setdefault(key, {"key": key, "name": f"{_MONTHS_HE[line.value_date.month - 1]} {line.value_date.year}",
                                        "in_agorot": 0, "out_agorot": 0, "rows": []})
        day = f"{line.value_date.day} ב{_MONTHS_HE[line.value_date.month - 1]}"
        month["rows"].append({"tx": line, "balance_agorot": balance, "day": day})
        ignored = line.match_status == BankMatchStatus.IGNORED
        if line.amount_agorot > 0:
            month["in_agorot"] += line.amount_agorot
            view["in_agorot"] += line.amount_agorot
            view["in_count"] += 1
        elif line.amount_agorot < 0:
            month["out_agorot"] -= line.amount_agorot
            view["out_agorot"] -= line.amount_agorot
            view["out_count"] += 1
            if ignored:                 # money that left the account, but not an expense of the building
                view["ignored_out_agorot"] -= line.amount_agorot
                view["ignored_out_count"] += 1
            else:
                spent[paid_to(line)] = spent.get(paid_to(line), 0) - line.amount_agorot
        if ignored:
            view["ignored"] += 1
        elif line.match_status == BankMatchStatus.UNMATCHED:
            view["waiting"] += 1
        else:
            view["identified"] += 1

    groups = sorted(spent.items(), key=lambda item: (-item[1], item[0]))
    if len(groups) > BANK_SPENDING_GROUPS + 1:
        groups = groups[:BANK_SPENDING_GROUPS] + [("כל השאר", sum(amount for _, amount in groups[BANK_SPENDING_GROUPS:]))]
    newest = next(iter(months.values()))
    total_spent = view["out_agorot"] - view["ignored_out_agorot"]
    view.update(months=list(months.values()), rows=len(shown), start=start, end=last,
                net_agorot=view["in_agorot"] - view["out_agorot"], spending_agorot=total_spent,
                spending=[{"label": label, "agorot": amount, "percent": (amount * 200 + total_spent) // (2 * total_spent)}
                          for label, amount in groups],
                last_month={"name": _MONTHS_HE[last.month - 1], "net_agorot": newest["in_agorot"] - newest["out_agorot"]})
    return view


@router.get("/bank", response_class=HTMLResponse)
def bank(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
         db: Session = Depends(get_db)) -> HTMLResponse:
    today = local_today()
    # a line dated after today waits for its day, here as in the reconciliation
    queue = [tx for tx in bank_import.unmatched_queue(db, building.id) if tx.value_date <= today]
    open_expenses = list(db.scalars(select(Expense).where(
        Expense.building_id == building.id,
        Expense.status.in_([ExpenseStatus.APPROVED, ExpenseStatus.IN_PAYMENT_BATCH, ExpenseStatus.PAID]),
        Expense.category != common.CLEARING_FEE_CATEGORY).order_by(Expense.id.desc()).limit(200)))
    matched_expense_ids = set(db.scalars(select(BankTransaction.matched_expense_id).where(
        BankTransaction.building_id == building.id, BankTransaction.matched_expense_id.is_not(None))))
    open_expenses = [e for e in open_expenses if e.id not in matched_expense_ids]
    return page(request, "committee/bank.html", user, building, db, title="דף בנק", queue=queue,
                view=bank_view(db, building.id), today=today,
                reconciliation=ledger.reconcile(db, building.id, today), units=charges.building_units(db, building.id),
                open_expenses=open_expenses, vendors=alerts.vendor_names(db, {e.vendor_id for e in open_expenses}))


def _after_bank_change(db: Session, building_id: int) -> str:
    """A blocked month may now be closable (plan 4.7 step 1)."""
    done = reports.retry_blocked(db, building_id)
    if not done:
        return ""
    return " " + " ".join(f"חודש {web.fmt_period(r.period)} נסגר והדוח הופק." for r in done)


@router.post("/bank/upload")
async def bank_upload(building_id: int, file: UploadFile = File(...), user: CurrentUser = Depends(get_current_user),
                      db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/bank")
    try:
        data = await core_api._read_upload(file, {".csv", ".xlsx", ".xls"})
    except HTTPException as exc:
        return redirect(target, err=f"{exc.detail}. אפשר להעלות קובץ CSV או Excel שהורד מאתר הבנק.")
    lock(db)
    try:
        result = bank_import.import_statement(db, building_id, data, file.filename or "")
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    if not result.ok:
        db.rollback()
        # the importer's hint about a manual column mapping is for its callers in code: this screen has no such form
        errors = [e.replace(" אפשר להגדיר מיפוי עמודות ידני.", " צריך להוריד מאתר הבנק את פירוט התנועות עם שורת הכותרות.")
                  for e in result.errors[:5]]
        more = f" (ועוד {len(result.errors) - 5} שגיאות)" if len(result.errors) > 5 else ""
        return redirect(target, err="הקובץ לא נקלט, ולא נשמר ממנו דבר: " + "; ".join(errors) + more)
    matched = len(result.match.matched) if result.match else 0
    # the screen leaves out lines dated after today, so the message counts as the screen does
    today = local_today()
    waiting = sum(1 for tx in bank_import.unmatched_queue(db, building_id) if tx.value_date <= today)
    future = (db.scalar(select(func.count()).select_from(BankTransaction).where(
        BankTransaction.id.in_(result.transaction_ids), BankTransaction.value_date > today)) or 0) if result.transaction_ids else 0
    later = ("" if not future else " תנועה אחת בתאריך עתידי תיכלל כשיגיע התאריך שלה." if future == 1
             else f" {future} תנועות בתאריך עתידי ייכללו כשיגיע התאריך שלהן.")
    extra = _after_bank_change(db, building_id)
    db.commit()
    return redirect(target, ok=(f"דף הבנק נקלט: {result.inserted} תנועות חדשות ({result.duplicates} כבר היו במערכת). "
                                f"זוהו אוטומטית {matched}; ממתינות לזיהוי ידני {waiting}.{later}{extra}"))


def _bank_action(db: Session, building_id: int, action, ok: str) -> Response:
    target = url(building_id, "/bank")
    try:
        action()
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    extra = _after_bank_change(db, building_id)
    db.commit()
    return redirect(target, ok=ok + extra)


@router.post("/bank/transactions/{transaction_id}/match-unit")
def bank_match_unit(building_id: int, transaction_id: int, unit_id: int = Form(...),
                    user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    lock(db)
    own(db, BankTransaction, transaction_id, building_id, "התנועה")
    unit = unit_of(db, unit_id, building_id)
    return _bank_action(db, building_id, lambda: bank_import.match_to_unit(db, building_id, transaction_id, unit.id),
                        f"ההעברה שויכה לדירה {unit.number}, ונרשם תשלום עם קבלה.")


@router.post("/bank/transactions/{transaction_id}/match-expense")
def bank_match_expense(building_id: int, transaction_id: int, expense_id: int = Form(...),
                       user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    own(db, BankTransaction, transaction_id, building_id, "התנועה")
    own(db, Expense, expense_id, building_id, "ההוצאה")
    return _bank_action(db, building_id, lambda: bank_import.match_to_expense(db, building_id, transaction_id, expense_id),
                        "התנועה שויכה להוצאה.")


@router.post("/bank/transactions/{transaction_id}/ignore")
def bank_ignore(building_id: int, transaction_id: int, reason: str = Form(""), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> Response:
    own(db, BankTransaction, transaction_id, building_id, "התנועה")
    if not reason.strip():
        return redirect(url(building_id, "/bank"), err="צריך לכתוב למה התנועה אינה שייכת לפנקס.")
    return _bank_action(db, building_id, lambda: bank_import.ignore_transaction(db, building_id, transaction_id, reason.strip()[:300]),
                        "התנועה סומנה כלא שייכת לפנקס.")


# =============================================================================================
# Vendors
# =============================================================================================
@router.get("/vendors", response_class=HTMLResponse)
def vendors(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
            db: Session = Depends(get_db)) -> HTMLResponse:
    rows = vendor_quality.building_vendors(db, building.id)
    phones = {v.id: v.phone_e164 for v in db.scalars(select(Vendor).where(Vendor.id.in_([r["vendor_id"] for r in rows] or [0])))}
    return page(request, "committee/vendors.html", user, building, db, title="ספקים", rows=rows, phones=phones,
                today=local_today(), soon=local_today() + timedelta(days=30))


# =============================================================================================
# Documents: agreement, protocols, uploads
# =============================================================================================
@router.get("/documents", response_class=HTMLResponse)
def documents_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> HTMLResponse:
    return documents_view(request, building, user, db)


def documents_view(request: Request, building: Building, user: CurrentUser, db: Session, form: dict | None = None,
                   status: int = 200) -> HTMLResponse:
    """The documents screen. `form` is the upload that was not accepted (see pad_form)."""
    agreements = list(db.scalars(select(Agreement).where(Agreement.building_id == building.id).order_by(Agreement.id.desc())))
    assemblies = list(db.scalars(select(AssemblyResolution).where(AssemblyResolution.building_id == building.id)
                                 .order_by(AssemblyResolution.id.desc())))
    docs = list(db.scalars(select(Document).where(Document.building_id == building.id).order_by(Document.id.desc())))
    return page(request, "committee/documents.html", user, building, db, title="מסמכים", agreements=agreements,
                assemblies=assemblies, docs=docs, doc_types=[t.value for t in DocumentType],
                names=alerts.person_names(db, {a.signed_by_person_id for a in agreements} | {d.uploaded_by_person_id for d in docs}),
                units=charges.building_units(db, building.id), form=form, status=status)


@router.post("/documents")
async def upload_document(request: Request, building_id: int, file: UploadFile | None = File(None), doc_type: str = Form(""),
                          title: str = Form(""), unit_id: str = Form(""), building: Building = Depends(building_of),
                          user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """An upload that is not accepted comes back open with the type, the title and the unit that
    were chosen; only the file has to be chosen again (a browser never refills it)."""
    target = url(building_id, "/documents")

    def fail(message: str) -> Response:
        db.rollback()
        return documents_view(request, building, user, db, status=422, form=pad_form(
            "document", message, doc_type=doc_type, title=title, unit_id=unit_id))

    if file is None or not file.filename:
        return fail("צריך לבחור קובץ להעלאה.")
    try:
        await core_api.upload_document(building_id, file=file, doc_type=doc_type, unit_id=int(unit_id) if unit_id.strip().isdigit() else None,
                                       debt_case_id=None, title=title.strip()[:300] or None, notes=None, user=user, db=db)
    except HTTPException as exc:
        return fail(str(exc.detail).rstrip(".") + ". את הקובץ צריך לבחור שוב.")
    return redirect(target, ok="המסמך נשמר.")


@router.get("/documents/{document_id}/file")
def document_file(building_id: int, document_id: int, db: Session = Depends(get_db)) -> Response:
    doc = own(db, Document, document_id, building_id, "המסמך")
    audit.record(db, action="document_downloaded", entity="documents", entity_id=doc.id, building_id=building_id)
    db.commit()
    return web.file_response(doc.file_path, filename=doc.original_filename or f"document-{doc.id}")


@router.get("/documents/agreements/{agreement_id}.pdf")
def agreement_file(building_id: int, agreement_id: int, db: Session = Depends(get_db)) -> Response:
    """The signed file when one was stored; otherwise the agreement text filled with the
    building's details (a copy for reading, not the signed original)."""
    agreement = own(db, Agreement, agreement_id, building_id, "ההסכם")
    if agreement.file_path and files.get_storage().exists(agreement.file_path):
        return web.file_response(agreement.file_path, filename=f"heskem-nihul-{agreement.version}.pdf", inline=True)
    if agreement.type != AgreementType.MANAGEMENT:
        raise HTTPException(status_code=404, detail="הקובץ לא נמצא")
    doc = documents.render_pdf(db, "management-agreement", building_id, strict=False)
    return web.bytes_response(doc.pdf, f"heskem-nihul-{agreement.version}-otek.pdf", inline=True)


@router.get("/documents/assemblies/{assembly_id}.pdf")
def assembly_protocol(building_id: int, assembly_id: int, db: Session = Depends(get_db)) -> Response:
    assembly = own(db, AssemblyResolution, assembly_id, building_id, "הפרוטוקול")
    if assembly.protocol_file_path and files.get_storage().exists(assembly.protocol_file_path):
        return web.file_response(assembly.protocol_file_path, filename=f"protokol-{assembly.id}.pdf", inline=True)
    doc = documents.render_pdf(db, "assembly-kit", building_id, section="protocol", assembly_resolution_id=assembly.id, strict=False)
    return web.bytes_response(doc.pdf, f"protokol-{assembly.id}.pdf", inline=True)


# =============================================================================================
# Reports: month close, monthly PDFs, six-monthly statement, annual pack, ledger
# =============================================================================================
@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                 db: Session = Depends(get_db)) -> HTMLResponse:
    rows = list(db.scalars(select(MonthlyReport).where(MonthlyReport.building_id == building.id).order_by(MonthlyReport.period.desc())))
    today = local_today()
    current = period_of(today)
    first = period_of(building.start_date) if building.start_date else common.shift_period(current, -12)
    closable, cursor = [], common.shift_period(current, -1)
    while cursor >= first and len(closable) < 12:
        closable.append(cursor)
        cursor = common.shift_period(cursor, -1)
    generated = list(db.scalars(select(Document).where(Document.building_id == building.id, Document.notes == "generated")
                                .order_by(Document.id.desc())))
    return page(request, "committee/reports.html", user, building, db, title="דוחות", rows=rows, closable=closable,
                years=[today.year, today.year - 1], generated=generated, this_year=today.year,
                default_half=1 if today.month > 6 else 2, default_half_year=today.year if today.month > 6 else today.year - 1)


@router.post("/reports/close")
def close_month(building_id: int, period: str = Form(...), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/reports")
    if not common.PERIOD_RE.match(period) or period >= period_of(local_today()):
        return redirect(target, err="אפשר לסגור רק חודש שהסתיים.")
    try:
        report = reports.close_month(db, building_id, period)
    except ACTION_ERRORS as exc:
        db.rollback()
        return redirect(target, err=explain(exc))
    db.commit()
    name = web.fmt_period(period)
    if report.status == ReportStatus.BLOCKED:
        gaps = len((report.totals_json or {}).get("gaps", []))
        found = "נמצא פער אחד" if gaps == 1 else f"נמצאו {gaps} פערים"
        return redirect(target, err=f"אי אפשר לסגור את {name}: {found}. הרשימה מופיעה למטה.")
    if report.status == ReportStatus.SENT:
        return redirect(target, ok=f"חודש {name} נסגר, והדוח נשלח לנציגות ולבעלי הדירות.")
    return redirect(target, ok=f"חודש {name} נסגר והדוח הופק. הוא יישלח אחרי בדיקה של מנהל החברה.")


@router.get("/reports/{report_id}/{version}.pdf")
def report_file(building_id: int, report_id: int, version: str, db: Session = Depends(get_db)) -> Response:
    report = own(db, MonthlyReport, report_id, building_id, "הדוח")
    key = {"committee": report.committee_pdf_path, "residents": report.residents_pdf_path}.get(version)
    if not key:
        raise HTTPException(status_code=404, detail="הדוח עוד לא הופק")
    audit.record(db, action="report_downloaded", entity="monthly_reports", entity_id=report.id, building_id=building_id,
                 after={"version": version})
    db.commit()
    return web.file_response(key, filename=f"doch-chodshi-{report.period}-{version}.pdf", inline=True)


@router.get("/reports/half-year.pdf")
def half_year_file(building_id: int, year: int, half: int, building: Building = Depends(building_of),
                   db: Session = Depends(get_db)) -> Response:
    if half not in (1, 2) or not 2000 <= year <= 2100:
        raise HTTPException(status_code=422, detail="התקופה אינה תקינה")
    return web.bytes_response(reports.half_year_report_pdf(db, building.id, year, half), f"doch-chatzi-shnati-{year}-{half}.pdf",
                              inline=True)


@router.get("/reports/annual-pack.zip")
def annual_pack_file(building_id: int, year: int, building: Building = Depends(building_of),
                     db: Session = Depends(get_db)) -> Response:
    if not 2000 <= year <= 2100:
        raise HTTPException(status_code=422, detail="השנה אינה תקינה")
    return web.bytes_response(reports.annual_pack(db, building.id, year), f"chavilat-asefa-{year}.zip")


@router.get("/reports/ledger.{fmt}")
def ledger_file(building_id: int, fmt: str, year: int | None = None, building: Building = Depends(building_of),
                db: Session = Depends(get_db)) -> Response:
    start, end = (date(year, 1, 1), date(year, 12, 31)) if year else (None, None)
    if fmt == "csv":
        data = ledger.ledger_csv(db, building.id, start, end)
    elif fmt == "pdf":
        data = ledger.ledger_pdf(db, building.id, start, end)
    else:
        raise HTTPException(status_code=404, detail="הקובץ לא נמצא")
    audit.record(db, action="ledger_downloaded", entity="buildings", entity_id=building.id, building_id=building.id)
    db.commit()
    return web.bytes_response(data, f"pinkas-{year or 'all'}.{fmt}")


# =============================================================================================
# Full export (plan 4.8 step 4)
# =============================================================================================
@router.get("/export", response_class=HTMLResponse)
def export_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> HTMLResponse:
    return page(request, "committee/export.html", user, building, db, title="ייצוא מלא", items=reports.EXPORT_ITEMS)


_exporting: set[int] = set()                    # buildings whose export is being built in this process
_exporting_guard = threading.Lock()


@router.post("/export")
def export_download(building_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """Builds the hand-over zip. Rendering every PDF of a building takes from seconds to minutes, so
    the database write lock is NOT held while it runs (it used to be: every other write of every
    building waited, and failed after the lock timeout). Receipts that have no file yet get one
    first, each in a short transaction of its own; the zip is then built by reading only; the audit
    row is written at the end. One export per building at a time: a second request is told to wait."""
    with _exporting_guard:
        if building_id in _exporting:
            return redirect(url(building_id, "/export"), err="הקובץ של הבניין כבר בהכנה. ההכנה נמשכת עד כמה דקות; "
                                                             "אפשר לנסות שוב כשההורדה הקודמת מסתיימת.")
        _exporting.add(building_id)
    try:
        storage = files.get_storage()
        for receipt_id, key in db.execute(select(Receipt.id, Receipt.file_path).where(Receipt.building_id == building_id)
                                          .order_by(Receipt.number)).all():
            if key and storage.exists(key):
                continue
            pdf = receipts.render_receipt_pdf(db, db.get(Receipt, receipt_id))     # the slow part, by reading only
            lock(db)                              # a write of a few milliseconds: where this receipt's file is
            receipt = db.get(Receipt, receipt_id)
            receipt.file_path = storage.save(receipts.receipt_key(receipt.building_id, receipt.number), pdf)
            db.commit()
        db.rollback()
        built = reports.build_export(db, building_id, record=False)
        db.rollback()                             # the long read is over; the audit row gets a fresh, short transaction
        audit.record(db, action="full_export_built", entity="buildings", entity_id=building_id, building_id=building_id,
                     after={"files": len(built.filenames)})
        db.commit()
    finally:
        with _exporting_guard:
            _exporting.discard(building_id)
    return web.bytes_response(built.zip_bytes, f"export-building-{building_id}-{local_today().isoformat()}.zip")
