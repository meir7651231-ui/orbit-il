"""Standing monthly card charges (plan 4.2 steps 2 and 6).

A payer who ticks "monthly standing charge" on the hosted payment page gives the
clearing company a token; the webhook hands it to register_mandate(). We keep only the
token (never card details, plan 2.6).

- 1st of the month, 09:00 (`charge_recurring`): every active mandate is charged the
  open amount of THIS month's monthly charge only. Older debts and special charges are
  never taken from a card automatically; they go through the payment request and the
  debt ladder.
- A failed charge is tried once more 3 days later (`retry_failed_charges`). If that
  fails too, the mandate becomes `failed` and the payer is asked to pay by link and
  renew the standing charge.
Every attempt carries an idempotency key (mandate, period, attempt number), so a job
that runs twice never charges a card twice.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.billing import common, notify, payments
from app.billing.common import BillingError, ils
from app.core import audit
from app.core.models import (
    Building,
    Charge,
    ChargeType,
    MandateStatus,
    Payment,
    PaymentMethod,
    PaymentSource,
    Person,
    RecurringMandate,
    Unit,
)
from app.core.timeutil import format_period, period_of, to_local

log = logging.getLogger(__name__)
RETRY_AFTER_DAYS = 3


def active_mandate(db: Session, unit_id: int) -> RecurringMandate | None:
    return db.scalars(select(RecurringMandate).where(
        RecurringMandate.unit_id == unit_id, RecurringMandate.status == MandateStatus.ACTIVE)
        .order_by(RecurringMandate.id.desc())).first()


def register_mandate(db: Session, unit_id: int, person_id: int | None, token: str) -> RecurringMandate:
    """Store the token of a new standing charge. A unit has one active mandate: an
    older one is cancelled. Registering the same token again changes nothing."""
    if not token:
        raise BillingError("a mandate needs a provider token")
    common.get_unit(db, unit_id)
    current = active_mandate(db, unit_id)
    if current is not None and current.provider_token == token:
        return current
    for old in db.scalars(select(RecurringMandate).where(
            RecurringMandate.unit_id == unit_id, RecurringMandate.status == MandateStatus.ACTIVE)):
        old.status = MandateStatus.CANCELLED
    mandate = RecurringMandate(unit_id=unit_id, person_id=person_id, provider_token=token,
                               status=MandateStatus.ACTIVE, fail_count=0)
    db.add(mandate)
    db.flush()
    return mandate


def cancel_mandate(db: Session, mandate_id: int, reason: str = "") -> RecurringMandate:
    mandate = db.get(RecurringMandate, mandate_id)
    if mandate is None:
        raise BillingError(f"mandate {mandate_id} not found")
    if mandate.status != MandateStatus.CANCELLED:
        mandate.status = MandateStatus.CANCELLED
        unit = db.get(Unit, mandate.unit_id)
        audit.record(db, action="mandate_cancelled", entity="recurring_mandates", entity_id=mandate.id,
                     building_id=unit.building_id if unit else None, after={"reason": reason[:300]})
        db.flush()
    return mandate


def cancel_all_for_building(db: Session, building_id: int, reason: str = "סיום התקשרות") -> int:
    """Offboarding (plan 4.8 step 5): tokens are never handed to the next manager."""
    mandates = db.scalars(select(RecurringMandate).join(Unit, Unit.id == RecurringMandate.unit_id).where(
        Unit.building_id == building_id, RecurringMandate.status == MandateStatus.ACTIVE)).all()
    for mandate in mandates:
        cancel_mandate(db, mandate.id, reason)
    return len(mandates)


def period_due(db: Session, unit_id: int, period: str) -> int:
    """Open amount of the unit's monthly charge(s) for one period."""
    charges = db.scalars(select(Charge).where(Charge.unit_id == unit_id, Charge.period == period,
                                              Charge.type == ChargeType.MONTHLY)).all()
    return sum(max(payments.charge_balance(db, c), 0) for c in charges)


@dataclass
class RecurringRun:
    period: str
    charged: list[int] = field(default_factory=list)       # mandate ids
    failed: list[int] = field(default_factory=list)
    stopped: list[int] = field(default_factory=list)       # became `failed` after the retry
    nothing_due: list[int] = field(default_factory=list)


def _attempt(db: Session, mandate: RecurringMandate, unit: Unit, period: str, attempt_no: int) -> bool | None:
    """Charge one mandate. True = paid, False = declined, None = nothing was due."""
    amount = period_due(db, unit.id, period)
    if amount <= 0:
        mandate.last_charged_period = period
        mandate.fail_count = 0
        return None
    key = f"mandate-{mandate.id}-{period}-{attempt_no}"
    try:
        result = factory.get_payments().charge_token(unit.building_id, mandate.provider_token, amount, key)
    except Exception as exc:  # noqa: BLE001 - a provider outage is handled like a declined charge
        log.warning("charge_token failed for mandate %s: %s", mandate.id, exc)
        result = None
    if result is None or not result.success or not result.provider_payment_id:
        mandate.fail_count = (mandate.fail_count or 0) + 1
        audit.record(db, action="recurring_charge_failed", entity="recurring_mandates", entity_id=mandate.id,
                     building_id=unit.building_id,
                     after={"period": period, "attempt": attempt_no, "amount_agorot": amount,
                            "error": getattr(result, "error_code", None) or "provider_error"})
        db.flush()
        return False
    already = db.scalar(select(Payment.id).where(Payment.provider_payment_id == result.provider_payment_id))
    if already is None:
        payments.record_payment(
            db, building_id=unit.building_id, unit_id=unit.id, amount_agorot=amount, method=PaymentMethod.CARD.value,
            source=PaymentSource.WEBHOOK.value, payer_person_id=mandate.person_id,
            provider_payment_id=result.provider_payment_id, fee_agorot=result.fee_agorot or 0)
    mandate.last_charged_period = period
    mandate.fail_count = 0
    db.flush()
    return True


def _mandates_to_charge(db: Session) -> list[tuple[RecurringMandate, Unit]]:
    rows = db.execute(
        select(RecurringMandate, Unit).join(Unit, Unit.id == RecurringMandate.unit_id)
        .join(Building, Building.id == Unit.building_id)
        .where(RecurringMandate.status == MandateStatus.ACTIVE, Building.status.in_(common.BILLABLE_STATUSES))
        .order_by(RecurringMandate.id)).all()
    return [(mandate, unit) for mandate, unit in rows]


def charge_recurring(db: Session, now: datetime) -> RecurringRun:
    """Body of the `charge_recurring` job (1st of the month)."""
    period = period_of(to_local(now).date())
    run = RecurringRun(period=period)
    for mandate, unit in _mandates_to_charge(db):
        if mandate.last_charged_period == period:
            continue
        mandate.fail_count = 0          # a new month starts clean
        outcome = _attempt(db, mandate, unit, period, 1)
        (run.nothing_due if outcome is None else run.charged if outcome else run.failed).append(mandate.id)
    return run


def retry_failed_charges(db: Session, now: datetime) -> RecurringRun:
    """Body of the daily `retry_failed_charges` job: the second and last attempt, from
    the 4th of the month (3 days after the first one)."""
    local = to_local(now).date()
    period = period_of(local)
    run = RecurringRun(period=period)
    if local.day < 1 + RETRY_AFTER_DAYS:
        return run
    for mandate, unit in _mandates_to_charge(db):
        if mandate.last_charged_period == period or (mandate.fail_count or 0) < 1:
            continue
        outcome = _attempt(db, mandate, unit, period, 2)
        if outcome is None:
            run.nothing_due.append(mandate.id)
        elif outcome:
            run.charged.append(mandate.id)
        else:
            mandate.status = MandateStatus.FAILED
            run.stopped.append(mandate.id)
            _notify_stopped(db, mandate, unit, period)
    db.flush()
    return run


def _notify_stopped(db: Session, mandate: RecurringMandate, unit: Unit, period: str) -> None:
    building = db.get(Building, unit.building_id)
    person = db.get(Person, mandate.person_id) if mandate.person_id else None
    recipients = [person] if person is not None else common.payers_of(db, unit.id)
    balance = payments.unit_balance(db, unit.id)
    if balance <= 0:
        return
    link = payments.payment_link(db, unit.id, amount_agorot=balance, allow_recurring=True)
    for recipient in recipients:
        text = (f"שלום {recipient.full_name},\n"
                f"לא הצלחנו לחייב את כרטיס האשראי בחיוב החודשי הקבוע של דירה {unit.number} ב{building.address} "
                f"לחודש {format_period(period)}, גם בניסיון שני. החיוב הקבוע הופסק.\n"
                f"הסכום לתשלום: {ils(balance)} ₪.\n"
                f"לתשלום ולחידוש החיוב הקבוע: {link.url}\n"
                f"להעברה בנקאית: בנק {building.bank_name or ''}, סניף {building.bank_branch or ''}, "
                f"חשבון {building.bank_account or ''} (על שם הבית המשותף). נא לציין את מספר הדירה.\n"
                f"{notify.signature()}")
        notify.send(db, recipient, notify.T_RECURRING_FAILED, text,
                    {"recipient_name": recipient.full_name, "unit_number": unit.number,
                     "amount": ils(balance), "payment_link": link.url, "period": format_period(period)},
                    building_id=building.id)
