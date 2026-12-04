"""Criteria 1 and 2: monthly amounts per fee method, and no duplicates on a second run."""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from app.billing import charges, common, payments
from app.billing.common import BillingError
from app.core import models as m
from app.core import scheduler
from tests.billing.conftest import FEE, make_billing_building, units_of
from tests.conftest import fresh


def test_fixed_building_charges_every_unit_its_own_fee(db):
    building = make_billing_building(db, units=6)
    units = units_of(db, building)
    units[2].monthly_fee_agorot = 41_250
    created = charges.create_monthly_charges(db, building.id, "2027-01")
    assert len(created) == 6
    by_unit = {c.unit_id: c for c in created}
    assert by_unit[units[2].id].amount_agorot == 41_250
    assert all(by_unit[u.id].amount_agorot == FEE for u in units if u.id != units[2].id)
    first = created[0]
    assert (first.period, first.type, first.status, first.due_date) == ("2027-01", m.ChargeType.MONTHLY, m.ChargeStatus.OPEN, date(2027, 1, 10))


@pytest.mark.parametrize("budget,areas", [
    (1_000_000, [72.0, 80.0, 85.5, 92.0, 98.0, 105.25, 61.3]),      # does not divide evenly
    (777_777, [50.0, 50.0, 50.0]),                                   # equal areas: one agora left over
    (1, [70.0, 90.0, 80.0]),                                         # a single agora
    (2_400_000, [80.0] * 24),                                        # divides exactly
])
def test_by_area_charges_sum_to_the_budget_and_the_largest_unit_takes_the_rounding(db, budget, areas):
    building = make_billing_building(db, units=len(areas), areas=areas, fee_method=m.FeeMethod.BY_AREA,
                                     monthly_budget_agorot=budget)
    amounts = charges.monthly_amounts(db, building)
    units = units_of(db, building)
    assert sum(amounts.values()) == budget                            # to the agora
    weights = {u.id: common.area_hundredths(u.area_sqm) for u in units}
    total_weight = sum(weights.values())
    largest = min(units, key=lambda u: (-weights[u.id], u.id))
    for unit in units:
        floor_share = budget * weights[unit.id] // total_weight
        if unit.id == largest.id:
            assert amounts[unit.id] == floor_share + (budget - sum(budget * w // total_weight for w in weights.values()))
        else:
            assert amounts[unit.id] == floor_share                    # nobody else gets a rounding agora
    created = charges.create_monthly_charges(db, building.id, "2027-01")
    assert sum(c.amount_agorot for c in created) == budget
    assert all(isinstance(c.amount_agorot, int) for c in created)


def test_by_area_is_proportional_to_area(db):
    building = make_billing_building(db, units=3, areas=[50.0, 100.0, 150.0], fee_method=m.FeeMethod.BY_AREA,
                                     monthly_budget_agorot=600_000)
    amounts = list(charges.monthly_amounts(db, building).values())
    assert amounts == [100_000, 200_000, 300_000]
    charges.create_monthly_charges(db, building.id, "2027-01")
    assert [u.monthly_fee_agorot for u in units_of(db, building)] == amounts     # the unit card follows


def test_by_area_without_a_recorded_budget_splits_the_sum_of_unit_fees(db):
    building = make_billing_building(db, units=4, areas=[60.0, 70.0, 80.0, 90.0], fee_method=m.FeeMethod.BY_AREA, fee=30_001)
    assert sum(charges.monthly_amounts(db, building).values()) == 4 * 30_001


def test_by_area_refuses_a_unit_without_area(db):
    building = make_billing_building(db, units=2, areas=[60.0, 70.0], fee_method=m.FeeMethod.BY_AREA)
    units_of(db, building)[0].area_sqm = None
    with pytest.raises(BillingError):
        charges.monthly_amounts(db, building)


def test_second_run_for_the_same_month_creates_nothing(db, bld):
    first = charges.create_monthly_charges(db, bld.id, "2027-01")
    second = charges.create_monthly_charges(db, bld.id, "2027-01")
    assert len(first) == 24 and second == []
    assert db.scalar(select(func.count()).select_from(m.Charge)) == 24
    assert len(charges.create_monthly_charges(db, bld.id, "2027-02")) == 24      # another month is another matter


def test_the_scheduled_job_run_twice_creates_no_duplicates(db, bld):
    """Criterion 2 through the real job: once by run_key, and again when the guard is bypassed."""
    moment = datetime(2026, 12, 25, 6, 0, tzinfo=UTC)
    assert scheduler.run_scheduled("create_monthly_charges", moment) is True
    assert scheduler.run_scheduled("create_monthly_charges", moment) is False            # same run_key
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Charge)) == 24
    assert {c.period for c in db.scalars(select(m.Charge))} == {"2027-01"}                # the NEXT month
    scheduler.registered_jobs()["create_monthly_charges"](db, moment)                    # guard bypassed
    db.commit()
    assert db.scalar(select(func.count()).select_from(m.Charge)) == 24


def test_a_cancelled_charge_is_recreated_but_a_paid_one_is_not(db, bld):
    created = charges.create_monthly_charges(db, bld.id, "2027-01")
    charges.cancel_charge(db, created[0].id, "נוצר בטעות")
    payments.record_payment(db, building_id=bld.id, unit_id=created[1].unit_id, amount_agorot=FEE,
                            method="bank_transfer", source="manual")
    again = charges.create_monthly_charges(db, bld.id, "2027-01")
    assert [c.unit_id for c in again] == [created[0].unit_id]


def test_no_charges_before_the_building_started(db):
    building = make_billing_building(db, units=2, start=date(2027, 3, 1))
    assert charges.create_monthly_charges(db, building.id, "2027-02") == []
    assert len(charges.create_monthly_charges(db, building.id, "2027-03")) == 2


def test_special_charge_split_by_area_and_equal(db):
    building = make_billing_building(db, units=3, areas=[50.0, 100.0, 150.0])
    by_area = charges.create_special_charges(db, building.id, "2027-02", "תיקון גג", total_agorot=1_000_001, split="by_area")
    assert sum(c.amount_agorot for c in by_area) == 1_000_001
    assert [c.amount_agorot for c in by_area] == [166_666, 333_333, 500_002]
    equal = charges.create_special_charges(db, building.id, "2027-02", "צביעת חדר מדרגות", total_agorot=100_000, split="equal")
    assert [c.amount_agorot for c in equal] == [33_333, 33_333, 33_334]                  # the largest unit takes the agora
    assert charges.create_special_charges(db, building.id, "2027-02", "תיקון גג", total_agorot=1_000_001, split="by_area") == []
    assert all(c.type == m.ChargeType.SPECIAL for c in by_area + equal)
    per_unit = charges.create_special_charges(db, building.id, "2027-03", "מפתחות", per_unit_agorot=2_500)
    assert [c.amount_agorot for c in per_unit] == [2_500] * 3
    with pytest.raises(BillingError):
        charges.create_special_charges(db, building.id, "2027-03", "", total_agorot=100)
    with pytest.raises(BillingError):
        charges.create_special_charges(db, building.id, "2027-03", "x", total_agorot=100, per_unit_agorot=5)


def test_special_charge_rejects_units_of_another_building(db, two_buildings):
    other_unit = units_of(db, two_buildings["b"])[0]
    with pytest.raises(BillingError):
        charges.create_special_charges(db, two_buildings["a"].id, "2027-02", "גג", amounts={other_unit.id: 100})


def test_opening_balances_become_charges_once(db):
    building = make_billing_building(db, units=4, start=date(2027, 1, 1))
    units = units_of(db, building)
    units[0].opening_balance_agorot = 70_000
    units[1].opening_balance_agorot = 0
    units[2].opening_balance_agorot = -5_000        # a credit carried over: reported, not booked
    result = charges.create_opening_balance_charges(db, building.id)
    assert [(c.unit_id, c.amount_agorot, c.type, c.period, c.due_date) for c in result.created] == [
        (units[0].id, 70_000, m.ChargeType.OPENING_BALANCE, "2026-12", date(2027, 1, 1))]
    assert result.credit_unit_ids == [units[2].id]
    assert charges.create_opening_balance_charges(db, building.id).created == []
    # the old debt is paid before the new month (oldest first)
    charges.create_monthly_charges(db, building.id, "2027-01")
    payments.record_payment(db, building_id=building.id, unit_id=units[0].id, amount_agorot=80_000,
                            method="bank_transfer", source="manual")
    statuses = {c.type: c.status for c in db.scalars(select(m.Charge).where(m.Charge.unit_id == units[0].id))}
    assert statuses == {m.ChargeType.OPENING_BALANCE: m.ChargeStatus.PAID, m.ChargeType.MONTHLY: m.ChargeStatus.PARTIAL}


def test_charges_are_audited(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    db.commit()
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(
        m.AuditLog.entity == "charges", m.AuditLog.action == "create")) == 24
