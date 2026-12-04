"""Scheduled jobs and hooks of the billing package. app/main.py imports this module
(EXTENSION_MODULES), which registers:

- the payments-webhook hook (allocation, clearing fee, receipt, recurring token);
- the job bodies of plan 5.4 that belong to billing:
    create_monthly_charges          25th, 08:00   charges for the NEXT month
    company_invoices                1st,  08:30   our management-fee invoice
    charge_recurring                1st,  09:00   standing card charges
    send_payment_requests           1st,  10:00   WhatsApp payment request to the rest
    retry_failed_charges            daily 09:30   second attempt, 3 days after a failure
    debt_ladder                     daily 10:00   plan 4.6
    collection_status_to_committee  10th, 09:00   collected / open / in arrears

Each job works building by building and commits after each one, so one building's
failure does not undo the others; the failure is re-raised at the end and the scheduler
records the job as failed. Every step is idempotent, so a failed job can be run again
(scheduler.run_once(..., retry_failed=True)) without doing anything twice.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session

from app.billing import charges, common, company_billing, debt, ledger, notify, payments, recurring
from app.billing.common import ils
from app.core import audit, hooks, scheduler
from app.core.models import Building, Unit
from app.core.timeutil import format_period, period_of, to_local

log = logging.getLogger(__name__)


# ---- webhook hook -------------------------------------------------------------
def register_hooks() -> None:
    """Idempotent: safe to call again after tests restored the handler lists."""
    if payments.handle_payment_event not in hooks.payment_event_handlers:
        hooks.on_payment_event(payments.handle_payment_event)


register_hooks()


# ---- helpers --------------------------------------------------------------------
def _per_building(db: Session, name: str, work: Callable[[Building], object]) -> None:
    errors: list[str] = []
    common.write_lock(db)
    for building_id in [b.id for b in common.billable_buildings(db)]:
        try:
            common.write_lock(db)
            building = db.get(Building, building_id)
            with audit.actor(f"job:{name}"):
                work(building)
            db.commit()
        except Exception as exc:  # noqa: BLE001 - keep going; reported below
            db.rollback()
            log.exception("job %s failed for building %s", name, building_id)
            errors.append(f"building {building_id}: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError(f"{name}: " + "; ".join(errors))


# ---- payment requests (plan 4.2 step 2) ---------------------------------------------
def payment_request_text(building: Building, unit: Unit, person_name: str, period: str, period_amount: int,
                         total: int, link_url: str) -> str:
    lines = [f"שלום {person_name},"]
    if period_amount > 0:
        lines.append(f"התשלום החודשי לבית המשותף ב{building.address}, דירה {unit.number}, "
                     f"לחודש {format_period(period)}: {ils(period_amount)} ₪.")
    if total != period_amount:
        lines.append(f"סך הכול לתשלום, כולל יתרה קודמת: {ils(total)} ₪.")
    lines += [
        "",
        f"לתשלום בכרטיס אשראי או ב-Bit: {link_url}",
        "אפשר לסמן בקישור \"חיוב חודשי קבוע\", והתשלום יירד מעצמו בכל חודש.",
        f"להעברה בנקאית: בנק {building.bank_name or ''}, סניף {building.bank_branch or ''}, "
        f"חשבון {building.bank_account or ''} (על שם הבית המשותף). נא לציין את מספר הדירה.",
        "",
        "אחרי התשלום תישלח קבלה. שאלות? אפשר להשיב כאן.",
        notify.signature(),
    ]
    return "\n".join(lines)


def send_payment_request(db: Session, unit: Unit, period: str) -> int:
    """Ask the payer(s) of one unit to pay its open balance. Returns how many messages
    were queued. Skips units that owe nothing or that have an active standing charge.
    Once per unit and period."""
    total = payments.unit_balance(db, unit.id)
    if total <= 0 or recurring.active_mandate(db, unit.id) is not None:
        return 0
    if not scheduler.claim_in_session(db, "payment_request", f"payment_request:{unit.id}:{period}"):
        return 0
    building = db.get(Building, unit.building_id)
    link = payments.payment_link(db, unit.id, amount_agorot=total, allow_recurring=True)
    period_amount = recurring.period_due(db, unit.id, period)
    sent = 0
    for person in common.payers_of(db, unit.id):
        text = payment_request_text(building, unit, person.full_name, period, period_amount, total, link.url)
        row = notify.send(db, person, notify.T_PAYMENT_REQUEST, text,
                          {"recipient_name": person.full_name, "unit_number": unit.number, "period": period,
                           "amount": ils(total), "payment_link": link.url}, building_id=building.id)
        sent += row is not None
    return sent


# ---- collection status (plan 4.2 step 7) -----------------------------------------------
def collection_status_text(building: Building, status: ledger.CollectionStatus) -> str:
    return "\n".join([
        f"שלום, מצב הגבייה של {building.name} לחודש {format_period(status.period)}:",
        f"נגבה: {ils(status.collected_agorot)} ₪ מתוך {ils(status.charged_agorot)} ₪ ({status.rate_text}).",
        f"שילמו במלואו: {status.units_paid} דירות. שילמו חלק: {status.units_partial}. טרם שילמו: {status.units_open}.",
        f"סך החובות הפתוחים בבניין, מכל החודשים: {ils(status.total_debt_agorot)} ₪ ב-{status.units_in_debt} דירות.",
        "הפירוט לפי דירה נמצא בלוח הבקרה ומיועד לחברי הנציגות בלבד.",
        notify.signature(),
    ])


def send_collection_status(db: Session, building: Building, period: str) -> int:
    if not scheduler.claim_in_session(db, "collection_status", f"collection_status:{building.id}:{period}"):
        return 0
    status = ledger.collection_status(db, building.id, period)
    rows = notify.send_committee(db, building.id, notify.T_COMMITTEE_STATUS, collection_status_text(building, status),
                                 {"period": period, "collected": ils(status.collected_agorot),
                                  "charged": ils(status.charged_agorot), "rate": status.rate_text,
                                  "total_debt": ils(status.total_debt_agorot)}, approvers_only=False)
    return len(rows)


# ---- job bodies -----------------------------------------------------------------------
@scheduler.job("create_monthly_charges")
def create_monthly_charges(db: Session, now: datetime) -> None:
    """25th of the month: charges for the next month (plan 4.2 step 1). Also turns
    imported opening balances into charges the first time a building is charged."""
    period = period_of(common.add_months(to_local(now).date(), 1))

    def work(building: Building) -> None:
        charges.create_opening_balance_charges(db, building.id)
        charges.create_monthly_charges(db, building.id, period)

    _per_building(db, "create_monthly_charges", work)


@scheduler.job("company_invoices")
def company_invoices(db: Session, now: datetime) -> None:
    period = period_of(to_local(now).date())
    _per_building(db, "company_invoices", lambda building: company_billing.issue_invoice(db, building.id, period))


@scheduler.job("charge_recurring")
def charge_recurring(db: Session, now: datetime) -> None:
    common.write_lock(db)
    with audit.actor("job:charge_recurring"):
        recurring.charge_recurring(db, now)


@scheduler.job("retry_failed_charges")
def retry_failed_charges(db: Session, now: datetime) -> None:
    common.write_lock(db)
    with audit.actor("job:retry_failed_charges"):
        recurring.retry_failed_charges(db, now)


@scheduler.job("send_payment_requests")
def send_payment_requests(db: Session, now: datetime) -> None:
    period = period_of(to_local(now).date())

    def work(building: Building) -> None:
        for unit in charges.building_units(db, building.id):
            send_payment_request(db, unit, period)

    _per_building(db, "send_payment_requests", work)


@scheduler.job("debt_ladder")
def debt_ladder(db: Session, now: datetime) -> None:
    def work(building: Building) -> None:
        run = debt.run_ladder(db, now, building_id=building.id)
        if run.errors:
            db.commit()                 # keep what succeeded (and the error notes), then report
            raise RuntimeError("; ".join(run.errors))

    _per_building(db, "debt_ladder", work)


@scheduler.job("collection_status_to_committee")
def collection_status_to_committee(db: Session, now: datetime) -> None:
    period = period_of(to_local(now).date())
    _per_building(db, "collection_status_to_committee", lambda building: send_collection_status(db, building, period))
