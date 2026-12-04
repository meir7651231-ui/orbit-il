"""Payments: recording, allocation to charges (oldest first), partial payments,
overpayments (credit balance) and reversals (plan 4.2 steps 3-4).

The allocation model
--------------------
Every payment is fully described by its `payment_allocations` rows, and they ALWAYS sum
to the payment amount:
- a row with a charge_id is money assigned to that charge;
- a row without a charge_id is money not yet assigned: the unit's credit balance.
A new payment starts as one credit row and apply_credits() then moves credit to the
unit's open charges from the oldest to the newest. When new charges are created later
(the monthly run) the same function assigns waiting credit to them.

Unit balance = sum of live charges - sum of payments (positive: the unit owes money,
negative: the unit is in credit).

The clearing fee is the building's expense (plan 4.2): the payment is recorded gross,
so the unit balance drops by the full amount, and the fee is booked as an expense.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.base import PaymentEvent, PaymentLink
from app.billing import common
from app.billing.common import BillingError
from app.core import audit
from app.core.models import (
    Charge,
    ChargeStatus,
    Payment,
    PaymentAllocation,
    PaymentMethod,
    PaymentSource,
)
from app.core.timeutil import ensure_utc, utcnow

LIVE = (ChargeStatus.OPEN, ChargeStatus.PARTIAL)


# ----------------------------------------------------------------------------
# Reading balances
# ----------------------------------------------------------------------------
def charge_paid(db: Session, charge_id: int) -> int:
    return db.scalar(select(func.coalesce(func.sum(PaymentAllocation.amount_agorot), 0))
                     .where(PaymentAllocation.charge_id == charge_id)) or 0


def charge_balance(db: Session, charge: Charge) -> int:
    """What is still to be paid on a charge (0 for a cancelled one)."""
    if charge.status == ChargeStatus.CANCELLED:
        return 0
    return charge.amount_agorot - charge_paid(db, charge.id)


def open_charges(db: Session, unit_id: int) -> list[Charge]:
    """Open and partly paid charges of a unit, oldest first."""
    return list(db.scalars(select(Charge).where(Charge.unit_id == unit_id, Charge.status.in_(LIVE))
                           .order_by(Charge.period, Charge.due_date, Charge.id)))


def unit_credit(db: Session, unit_id: int) -> int:
    """Money the unit paid that is not assigned to any charge yet."""
    return db.scalar(
        select(func.coalesce(func.sum(PaymentAllocation.amount_agorot), 0))
        .join(Payment, Payment.id == PaymentAllocation.payment_id)
        .where(Payment.unit_id == unit_id, PaymentAllocation.charge_id.is_(None))) or 0


def unit_balance(db: Session, unit_id: int) -> int:
    """Live charges minus payments. Positive = debt, negative = credit."""
    charged = db.scalar(select(func.coalesce(func.sum(Charge.amount_agorot), 0))
                        .where(Charge.unit_id == unit_id, Charge.status != ChargeStatus.CANCELLED)) or 0
    paid = db.scalar(select(func.coalesce(func.sum(Payment.amount_agorot), 0))
                     .where(Payment.unit_id == unit_id)) or 0
    return charged - paid


def allocations_of(db: Session, payment_id: int) -> list[PaymentAllocation]:
    return list(db.scalars(select(PaymentAllocation).where(PaymentAllocation.payment_id == payment_id)
                           .order_by(PaymentAllocation.id)))


def allocated_total(db: Session, payment_id: int) -> int:
    return db.scalar(select(func.coalesce(func.sum(PaymentAllocation.amount_agorot), 0))
                     .where(PaymentAllocation.payment_id == payment_id)) or 0


# ----------------------------------------------------------------------------
# Allocation
# ----------------------------------------------------------------------------
def _refresh_status(db: Session, charge: Charge) -> None:
    if charge.status == ChargeStatus.CANCELLED:
        return
    paid = charge_paid(db, charge.id)
    if paid >= charge.amount_agorot:
        status = ChargeStatus.PAID
    elif paid > 0:
        status = ChargeStatus.PARTIAL
    else:
        status = ChargeStatus.OPEN
    if charge.status != status:
        charge.status = status


def apply_credits(db: Session, unit_id: int) -> int:
    """Assign the unit's waiting credit to its open charges, oldest charge first.
    Returns how many agorot were assigned. Safe to call at any time."""
    db.flush()
    available = unit_credit(db, unit_id)      # net: reversals of a credit count against it
    if available <= 0:
        return 0
    charges = open_charges(db, unit_id)
    if not charges:
        return 0
    credits = list(db.scalars(
        select(PaymentAllocation).join(Payment, Payment.id == PaymentAllocation.payment_id)
        .where(Payment.unit_id == unit_id, PaymentAllocation.charge_id.is_(None),
               PaymentAllocation.amount_agorot > 0)
        .order_by(Payment.received_at, PaymentAllocation.id)))
    assigned = 0
    for charge in charges:
        need = charge.amount_agorot - charge_paid(db, charge.id)
        while need > 0 and credits and available > 0:
            credit = credits[0]
            take = min(need, credit.amount_agorot, available)
            if take == credit.amount_agorot:
                credit.charge_id = charge.id
                credits.pop(0)
            else:
                credit.amount_agorot -= take
                db.add(PaymentAllocation(payment_id=credit.payment_id, charge_id=charge.id, amount_agorot=take))
            need -= take
            available -= take
            assigned += take
            db.flush()
        _refresh_status(db, charge)
        if available <= 0 or not credits:
            break
    db.flush()
    return assigned


# ----------------------------------------------------------------------------
# Recording
# ----------------------------------------------------------------------------
def process_new_payment(db: Session, payment: Payment, *, send_receipt: bool = True,
                        proactive: bool = True) -> Payment:
    """Everything that follows a new `payments` row: allocation, the clearing fee as an
    expense, the numbered receipt, the debt case of the unit, and sending the receipt.
    Called by record_payment() and by the payments webhook hook. Does not commit."""
    from app.billing import debt, expenses, receipts

    if payment.unit_id is None:
        raise BillingError("a payment must belong to a unit")
    if allocations_of(db, payment.id):
        return payment                                       # already processed
    db.add(PaymentAllocation(payment_id=payment.id, charge_id=None, amount_agorot=payment.amount_agorot))
    db.flush()
    apply_credits(db, payment.unit_id)
    expenses.record_clearing_fee(db, payment)
    receipt = receipts.issue_receipt(db, payment)
    debt.on_payment(db, payment.unit_id)
    if send_receipt:
        receipts.send_receipt(db, receipt, proactive=proactive)
    return payment


def record_payment(db: Session, *, building_id: int, unit_id: int, amount_agorot: int, method: str,
                   source: str, received_at: datetime | None = None, payer_person_id: int | None = None,
                   provider_payment_id: str | None = None, fee_agorot: int = 0,
                   send_receipt: bool = True, proactive: bool = True) -> Payment:
    """Record money that reached the building's account and process it (see
    process_new_payment). For a transaction that only records payments, call
    common.write_lock(db) first so receipt numbers are handed out one at a time."""
    unit = common.get_unit(db, unit_id, building_id)
    if not isinstance(amount_agorot, int) or isinstance(amount_agorot, bool) or amount_agorot <= 0:
        raise BillingError("amount_agorot must be a positive integer")
    if not isinstance(fee_agorot, int) or fee_agorot < 0 or fee_agorot > amount_agorot:
        raise BillingError("fee_agorot must be between 0 and the amount")
    if payer_person_id is None:
        payers = common.payers_of(db, unit.id)
        payer_person_id = payers[0].id if payers else None
    payment = Payment(building_id=building_id, unit_id=unit.id, payer_person_id=payer_person_id,
                      amount_agorot=amount_agorot, fee_agorot=fee_agorot, method=PaymentMethod(method),
                      provider_payment_id=provider_payment_id,
                      received_at=ensure_utc(received_at) if received_at else utcnow(),
                      source=PaymentSource(source))
    db.add(payment)
    db.flush()
    return process_new_payment(db, payment, send_receipt=send_receipt, proactive=proactive)


def find_reversal(db: Session, payment_id: int) -> Payment | None:
    return db.scalar(select(Payment).where(Payment.provider_payment_id == f"reversal:{payment_id}"))


def reverse_payment(db: Session, payment_id: int, reason: str) -> Payment:
    """Cancel a payment that did not really arrive (a refund by the clearing company, a
    returned cheque, a mistaken entry). Nothing is deleted: a second payment row with the
    negative amount is added, with allocations that mirror the original, so the charges
    it had covered are open again. Its receipt stays in the numbering; the reversal is
    shown on the unit statement. Idempotent."""
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise BillingError(f"payment {payment_id} not found")
    if payment.amount_agorot <= 0:
        raise BillingError("a reversal cannot be reversed")
    existing = find_reversal(db, payment.id)
    if existing is not None:
        return existing
    if not (reason or "").strip():
        raise BillingError("reversing a payment needs a reason")
    reversal = Payment(building_id=payment.building_id, unit_id=payment.unit_id,
                       payer_person_id=payment.payer_person_id, amount_agorot=-payment.amount_agorot,
                       fee_agorot=0, method=payment.method, provider_payment_id=f"reversal:{payment.id}",
                       received_at=utcnow(), source=payment.source)
    db.add(reversal)
    db.flush()
    touched: set[int] = set()
    for allocation in allocations_of(db, payment.id):
        db.add(PaymentAllocation(payment_id=reversal.id, charge_id=allocation.charge_id,
                                 amount_agorot=-allocation.amount_agorot))
        if allocation.charge_id is not None:
            touched.add(allocation.charge_id)
    db.flush()
    for charge_id in sorted(touched):
        _refresh_status(db, db.get(Charge, charge_id))
    db.flush()
    audit.record(db, action="payment_reversed", entity="payments", entity_id=payment.id,
                 building_id=payment.building_id,
                 after={"reversal_payment_id": reversal.id, "reason": reason.strip()[:300]})
    apply_credits(db, payment.unit_id)
    return reversal


# ----------------------------------------------------------------------------
# Payment links
# ----------------------------------------------------------------------------
def payment_link(db: Session, unit_id: int, *, amount_agorot: int | None = None,
                 allow_recurring: bool = True) -> PaymentLink:
    """A hosted payment page for the unit's open balance (or a given amount)."""
    unit = common.get_unit(db, unit_id)
    amount = unit_balance(db, unit.id) if amount_agorot is None else amount_agorot
    if amount <= 0:
        raise BillingError("nothing to pay")
    building = common.get_building(db, unit.building_id)
    description = f"תשלום לבית המשותף {building.name}, דירה {unit.number}"
    return factory.get_payments().create_payment_link(unit.building_id, unit.id, amount, description, allow_recurring)


# ----------------------------------------------------------------------------
# Hook for the payments webhook (registered in app/billing/jobs.py)
# ----------------------------------------------------------------------------
def handle_payment_event(db: Session, event: PaymentEvent, payment: Payment | None) -> None:
    """succeeded: allocate, book the fee, issue and send the receipt, and store the
    recurring-charge token if the payer asked for a standing monthly charge.
    refunded: reverse the original payment. failed: nothing to book (already audited)."""
    from app.billing import recurring

    if payment is not None:
        with audit.actor("provider:payments"):
            # the payer has just paid on the hosted page: the receipt is a reply, not a
            # proactive message, so it is sent at once
            process_new_payment(db, payment, proactive=False)
            if event.token:
                recurring.register_mandate(db, payment.unit_id, payment.payer_person_id, event.token)
        return
    if event.status == "refunded":
        original = db.scalar(select(Payment).where(Payment.provider_payment_id == event.provider_payment_id))
        if original is not None:
            with audit.actor("provider:payments"):
                reverse_payment(db, original.id, "זיכוי מחברת הסליקה")

