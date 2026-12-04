"""Criteria 3 and 5: allocation oldest first, partial payment, overpayment as a credit
balance, three months at once, allocations always equal the payment; the clearing fee
is an expense and the unit is cleared by the gross amount."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.billing import charges, common, ledger, payments
from app.billing.common import BillingError
from app.core import models as m
from tests.billing.conftest import FEE, units_of


def pay(db, building, unit, amount, **kwargs):
    kwargs.setdefault("method", "bank_transfer")
    kwargs.setdefault("source", "manual")
    return payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=amount, **kwargs)


def allocations(db, payment) -> list[tuple[str | None, int]]:
    rows = db.execute(select(m.Charge.period, m.PaymentAllocation.amount_agorot)
                      .select_from(m.PaymentAllocation).outerjoin(m.Charge, m.Charge.id == m.PaymentAllocation.charge_id)
                      .where(m.PaymentAllocation.payment_id == payment.id).order_by(m.PaymentAllocation.id)).all()
    return sorted(((period, amount) for period, amount in rows), key=lambda r: (r[0] is None, r[0] or ""))


def assert_allocations_equal_payments(db) -> None:
    """The invariant of criterion 3, checked on every payment in the database."""
    for payment in db.scalars(select(m.Payment)):
        assert payments.allocated_total(db, payment.id) == payment.amount_agorot, payment.id


def statuses(db, unit) -> dict[str, str]:
    return {c.period: c.status.value for c in db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id))}


@pytest.fixture
def three_months(db, bld):
    for period in ("2026-12", "2027-01", "2027-02"):
        charges.create_monthly_charges(db, bld.id, period)
    return units_of(db, bld)[0]


def test_partial_payment(db, bld, three_months):
    unit = three_months
    payment = pay(db, bld, unit, 10_000)
    assert allocations(db, payment) == [("2026-12", 10_000)]
    assert statuses(db, unit) == {"2026-12": "partial", "2027-01": "open", "2027-02": "open"}
    assert payments.unit_balance(db, unit.id) == 3 * FEE - 10_000
    second = pay(db, bld, unit, 30_000)                    # finishes December, starts January
    assert allocations(db, second) == [("2026-12", 25_000), ("2027-01", 5_000)]
    assert statuses(db, unit) == {"2026-12": "paid", "2027-01": "partial", "2027-02": "open"}
    assert_allocations_equal_payments(db)


def test_payment_for_three_months_is_allocated_oldest_first(db, bld, three_months):
    unit = three_months
    payment = pay(db, bld, unit, 3 * FEE)
    assert allocations(db, payment) == [("2026-12", FEE), ("2027-01", FEE), ("2027-02", FEE)]
    assert statuses(db, unit) == {"2026-12": "paid", "2027-01": "paid", "2027-02": "paid"}
    assert payments.unit_balance(db, unit.id) == 0 and payments.unit_credit(db, unit.id) == 0
    assert_allocations_equal_payments(db)


def test_overpayment_is_a_credit_balance_and_pays_the_next_charge(db, bld, three_months):
    unit = three_months
    payment = pay(db, bld, unit, 3 * FEE + 40_000)
    assert allocations(db, payment) == [("2026-12", FEE), ("2027-01", FEE), ("2027-02", FEE), (None, 40_000)]
    assert payments.unit_credit(db, unit.id) == 40_000
    assert payments.unit_balance(db, unit.id) == -40_000              # negative = credit
    assert_allocations_equal_payments(db)
    # the next month's charge is created: the credit pays it, and the rest stays as credit
    charges.create_monthly_charges(db, bld.id, "2027-03")
    assert allocations(db, payment)[-2:] == [("2027-03", FEE), (None, 5_000)]
    assert statuses(db, unit)["2027-03"] == "paid"
    assert payments.unit_credit(db, unit.id) == 5_000 and payments.unit_balance(db, unit.id) == -5_000
    # and the month after: the remaining credit covers part of it
    charges.create_monthly_charges(db, bld.id, "2027-04")
    assert statuses(db, unit)["2027-04"] == "partial"
    assert payments.unit_credit(db, unit.id) == 0 and payments.unit_balance(db, unit.id) == FEE - 5_000
    assert_allocations_equal_payments(db)


def test_payment_with_no_open_charge_is_all_credit(db, bld):
    unit = units_of(db, bld)[3]
    payment = pay(db, bld, unit, 12_345)
    assert allocations(db, payment) == [(None, 12_345)]
    assert payments.unit_balance(db, unit.id) == -12_345
    assert_allocations_equal_payments(db)


def test_many_mixed_payments_keep_the_invariant(db, bld, three_months):
    units = units_of(db, bld)
    amounts = [1, 99, 35_000, 34_999, 35_001, 70_000, 105_000, 250_000, 17_513, 5]
    for index, amount in enumerate(amounts):
        pay(db, bld, units[index % 5], amount)
    charges.create_monthly_charges(db, bld.id, "2027-03")
    charges.create_special_charges(db, bld.id, "2027-03", "תיקון גג", total_agorot=1_000_003)
    for index, amount in enumerate(amounts):
        pay(db, bld, units[(index + 2) % 5], amount)
    assert_allocations_equal_payments(db)
    for unit in units:
        charged = db.scalar(select(func.coalesce(func.sum(m.Charge.amount_agorot), 0)).where(m.Charge.unit_id == unit.id))
        paid = db.scalar(select(func.coalesce(func.sum(m.Payment.amount_agorot), 0)).where(m.Payment.unit_id == unit.id))
        assert payments.unit_balance(db, unit.id) == charged - paid
        # no charge is ever over-allocated, and credit exists only when nothing is open
        for charge in db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id)):
            assert 0 <= payments.charge_paid(db, charge.id) <= charge.amount_agorot
        if payments.unit_credit(db, unit.id) > 0:
            assert payments.open_charges(db, unit.id) == []


def test_clearing_fee_is_an_expense_and_the_unit_is_cleared_by_the_gross(db, bld):
    """Criterion 5."""
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    payment = pay(db, bld, unit, FEE, method="card", source="webhook", fee_agorot=610, provider_payment_id="p1")
    assert payments.unit_balance(db, unit.id) == 0                     # cleared by the gross 350.00
    assert payment.amount_agorot == FEE and payment.fee_agorot == 610
    fee = db.scalars(select(m.Expense).where(m.Expense.category == common.CLEARING_FEE_CATEGORY)).one()
    assert (fee.amount_agorot, fee.status, fee.building_id) == (610, m.ExpenseStatus.PAID, bld.id)
    totals = ledger.ledger_totals(db, bld.id)
    assert totals.income_agorot == FEE and totals.expenses_agorot == 610
    assert totals.expenses_by_category == {"עמלות סליקה": 610}
    # the building's cash position is the net amount
    assert ledger.reconcile(db, bld.id).ledger_balance_agorot == FEE - 610
    # a bank transfer has no fee and creates no expense
    pay(db, bld, units_of(db, bld)[1], FEE)
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 1


def test_fee_expense_is_booked_once(db, bld):
    from app.billing import expenses

    unit = units_of(db, bld)[0]
    payment = pay(db, bld, unit, FEE, method="bit", source="webhook", fee_agorot=715, provider_payment_id="p2")
    expenses.record_clearing_fee(db, payment)
    payments.process_new_payment(db, payment)                           # processing twice changes nothing
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 1
    assert db.scalar(select(func.count()).select_from(m.Receipt)) == 1
    assert_allocations_equal_payments(db)


def test_invalid_payments_are_rejected(db, bld, two_buildings):
    unit = units_of(db, bld)[0]
    for bad in (0, -5, 10.5, True):
        with pytest.raises(BillingError):
            pay(db, bld, unit, bad)
    with pytest.raises(BillingError):
        pay(db, bld, unit, 100, fee_agorot=200)
    with pytest.raises(BillingError):                                    # a unit of another building
        payments.record_payment(db, building_id=two_buildings["a"].id, unit_id=unit.id, amount_agorot=100,
                                method="cheque", source="manual")
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 0


def test_reversal_reopens_the_charges_and_keeps_the_invariant(db, bld, three_months):
    unit = three_months
    payment = pay(db, bld, unit, 2 * FEE + 1_000, method="cheque")
    reversal = payments.reverse_payment(db, payment.id, "הצ'ק חזר")
    assert reversal.amount_agorot == -(2 * FEE + 1_000)
    assert statuses(db, unit) == {"2026-12": "open", "2027-01": "open", "2027-02": "open"}
    assert payments.unit_balance(db, unit.id) == 3 * FEE
    assert payments.reverse_payment(db, payment.id, "שוב").id == reversal.id      # idempotent
    assert_allocations_equal_payments(db)
    with pytest.raises(BillingError):
        payments.reverse_payment(db, reversal.id, "x")
    # money paid afterwards is allocated normally
    later = pay(db, bld, unit, FEE)
    assert allocations(db, later) == [("2026-12", FEE)]
    assert_allocations_equal_payments(db)


def test_reversal_of_an_overpayment_cancels_the_credit(db, bld):
    unit = units_of(db, bld)[0]
    payment = pay(db, bld, unit, 50_000)
    payments.reverse_payment(db, payment.id, "הוקלד בטעות")
    assert payments.unit_credit(db, unit.id) == 0 and payments.unit_balance(db, unit.id) == 0
    charges.create_monthly_charges(db, bld.id, "2027-01")
    assert statuses(db, unit) == {"2027-01": "open"}                     # the cancelled credit pays nothing
    assert_allocations_equal_payments(db)


def test_cancelling_a_charge_returns_its_money_to_the_other_charges(db, bld, three_months):
    unit = three_months
    payment = pay(db, bld, unit, FEE)
    december = db.scalar(select(m.Charge).where(m.Charge.unit_id == unit.id, m.Charge.period == "2026-12"))
    charges.cancel_charge(db, december.id, "הבניין הצטרף רק בינואר")
    assert allocations(db, payment) == [("2027-01", FEE)]
    assert statuses(db, unit) == {"2026-12": "cancelled", "2027-01": "paid", "2027-02": "open"}
    assert payments.unit_balance(db, unit.id) == FEE
    assert_allocations_equal_payments(db)


def test_every_financial_change_is_in_the_audit_log(db, bld, three_months):
    pay(db, bld, three_months, FEE + 500, method="card", source="webhook", fee_agorot=610, provider_payment_id="aud1")
    db.commit()
    entities = {row for row in db.scalars(select(m.AuditLog.entity).where(m.AuditLog.action == "create"))}
    assert {"payments", "payment_allocations", "receipts", "expenses", "charges"} <= entities
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(
        m.AuditLog.entity == "charges", m.AuditLog.action == "update")) >= 2       # status changes
