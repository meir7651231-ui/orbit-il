"""Charges: monthly fees, special charges and opening balances (plan 4.2 step 1).

Monthly amounts:
- fee_method = fixed:   every unit pays its own units.monthly_fee_agorot;
- fee_method = by_area: the building's monthly budget (buildings.monthly_budget_agorot,
  or the sum of the units' fees when no budget is recorded) is split by floor area
  (section 58 of the Land Law). Shares are rounded down and the whole remainder is
  added to the largest unit, so the charges sum to the budget to the agora.

Creating charges is idempotent: a unit never gets two live charges of the same kind for
the same period (and, for special charges, the same description).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common
from app.billing.common import BillingError
from app.core import audit
from app.core.models import (
    Building,
    Charge,
    ChargeStatus,
    ChargeType,
    FeeMethod,
    PaymentAllocation,
    Unit,
)
from app.core.timeutil import format_period, local_today, period_of

DUE_DAY = 10          # a monthly charge is due on the 10th of its month (plan 4.2, 4.6)


def building_units(db: Session, building_id: int, *, active_only: bool = False) -> list[Unit]:
    """The units of a building. `active_only` (package 9): leave out units that were taken out of
    use (units.active = false); the functions that CREATE charges use it, lists and history do not."""
    stmt = select(Unit).where(Unit.building_id == building_id)
    if active_only:
        stmt = stmt.where(Unit.active.is_(True))
    return list(db.scalars(stmt.order_by(Unit.id)))


def monthly_budget(db: Session, building: Building) -> int:
    """The total the building collects per month."""
    if building.fee_method == FeeMethod.BY_AREA and building.monthly_budget_agorot is not None:
        return building.monthly_budget_agorot
    return sum(u.monthly_fee_agorot or 0 for u in building_units(db, building.id, active_only=True))


def monthly_amounts(db: Session, building: Building) -> dict[int, int]:
    """{unit_id: monthly charge in agorot} by the building's fee method (units in use only)."""
    units = building_units(db, building.id, active_only=True)
    if building.fee_method != FeeMethod.BY_AREA:
        return {u.id: u.monthly_fee_agorot or 0 for u in units}
    weights = {u.id: common.area_hundredths(u.area_sqm) for u in units}
    if not units:
        return {}
    if sum(weights.values()) <= 0:
        raise BillingError(f"building {building.id} is charged by area but its units have no area")
    if any(w <= 0 for w in weights.values()):
        raise BillingError(f"building {building.id} is charged by area but a unit has no area")
    return common.split_by_weights(monthly_budget(db, building), weights)


def _live_charge_exists(db: Session, unit_id: int, period: str, type_: ChargeType, description: str | None = None) -> bool:
    stmt = select(Charge.id).where(Charge.unit_id == unit_id, Charge.period == period, Charge.type == type_,
                                   Charge.status != ChargeStatus.CANCELLED)
    if description is not None:
        stmt = stmt.where(Charge.description == description)
    return db.scalar(stmt.limit(1)) is not None


def _apply_credits(db: Session, unit_ids: list[int]) -> None:
    from app.billing import payments

    for unit_id in unit_ids:
        payments.apply_credits(db, unit_id)


def create_monthly_charges(db: Session, building_id: int, period: str, *, due_date: date | None = None) -> list[Charge]:
    """One monthly charge per unit for `period`. Running it again creates nothing.
    Existing credit balances (overpayments) are applied to the new charges at once."""
    common.check_period(period)
    building = common.get_building(db, building_id)
    if building.start_date is not None and period < period_of(building.start_date):
        return []
    first = common.period_start(period)
    due = due_date or first.replace(day=DUE_DAY)
    amounts = monthly_amounts(db, building)
    created: list[Charge] = []
    for unit in building_units(db, building_id, active_only=True):
        amount = amounts.get(unit.id, 0)
        if building.fee_method == FeeMethod.BY_AREA and unit.monthly_fee_agorot != amount:
            unit.monthly_fee_agorot = amount          # keeps the unit card (and the letters) in step
        if amount <= 0 or _live_charge_exists(db, unit.id, period, ChargeType.MONTHLY):
            continue
        charge = Charge(building_id=building_id, unit_id=unit.id, period=period, type=ChargeType.MONTHLY,
                        amount_agorot=amount, due_date=due, status=ChargeStatus.OPEN,
                        description=f"תשלום חודשי {format_period(period)}")
        db.add(charge)
        created.append(charge)
    db.flush()
    _apply_credits(db, [c.unit_id for c in created])
    return created


def create_special_charges(db: Session, building_id: int, period: str, description: str, *,
                           total_agorot: int | None = None, per_unit_agorot: int | None = None,
                           amounts: dict[int, int] | None = None, split: str | None = None,
                           unit_ids: list[int] | None = None, due_date: date | None = None) -> list[Charge]:
    """A special charge that the assembly approved (a roof repair, a painting fund).

    Give exactly one of: total_agorot (split between the units: split="by_area" or
    "equal"; default: the building's fee method), per_unit_agorot, or amounts
    {unit_id: agorot}. Idempotent per (unit, period, description)."""
    common.check_period(period)
    description = (description or "").strip()
    if not description:
        raise BillingError("a special charge needs a description")
    if sum(x is not None for x in (total_agorot, per_unit_agorot, amounts)) != 1:
        raise BillingError("give exactly one of total_agorot, per_unit_agorot, amounts")
    building = common.get_building(db, building_id)
    units = building_units(db, building_id, active_only=True)
    if unit_ids is not None:
        wanted = set(unit_ids)
        if not wanted <= {u.id for u in units}:
            raise BillingError("a unit does not belong to this building")
        units = [u for u in units if u.id in wanted]
    if not units:
        raise BillingError("no units to charge")

    if amounts is not None:
        if not set(amounts) <= {u.id for u in units}:
            raise BillingError("a unit does not belong to this building")
        shares = dict(amounts)
    elif per_unit_agorot is not None:
        shares = {u.id: per_unit_agorot for u in units}
    else:
        split = split or ("by_area" if building.fee_method == FeeMethod.BY_AREA else "equal")
        if split == "by_area":
            shares = common.split_by_weights(total_agorot, {u.id: common.area_hundredths(u.area_sqm) for u in units})
        elif split == "equal":
            # equal shares; leftover agorot go to the largest unit, as in by_area
            largest = min(units, key=lambda u: (-common.area_hundredths(u.area_sqm), u.id))
            shares = {u.id: total_agorot // len(units) for u in units}
            shares[largest.id] += total_agorot - sum(shares.values())
        else:
            raise BillingError("split must be 'by_area' or 'equal'")
    if any(a < 0 for a in shares.values()):
        raise BillingError("amounts must not be negative")

    due = due_date or common.period_start(period).replace(day=DUE_DAY)
    created: list[Charge] = []
    for unit in units:
        amount = shares.get(unit.id, 0)
        if amount <= 0 or _live_charge_exists(db, unit.id, period, ChargeType.SPECIAL, description):
            continue
        charge = Charge(building_id=building_id, unit_id=unit.id, period=period, type=ChargeType.SPECIAL,
                        amount_agorot=amount, due_date=due, status=ChargeStatus.OPEN, description=description[:300])
        db.add(charge)
        created.append(charge)
    db.flush()
    _apply_credits(db, [c.unit_id for c in created])
    return created


@dataclass
class OpeningBalanceResult:
    created: list[Charge] = field(default_factory=list)
    # units whose imported opening balance is a credit (negative): not handled automatically
    credit_unit_ids: list[int] = field(default_factory=list)


def create_opening_balance_charges(db: Session, building_id: int, *, as_of: date | None = None) -> OpeningBalanceResult:
    """Turn units.opening_balance_agorot (debt carried over from before we started; set by
    the Excel import) into one `opening_balance` charge per unit. Idempotent: a unit gets
    at most one opening-balance charge. The charge is due on `as_of` (default: the
    building's start date, else today), and its period is the month before that date."""
    building = common.get_building(db, building_id)
    as_of = as_of or building.start_date or local_today()
    period = period_of(common.add_months(as_of, -1))
    result = OpeningBalanceResult()
    for unit in building_units(db, building_id):
        balance = unit.opening_balance_agorot or 0
        if balance < 0:
            result.credit_unit_ids.append(unit.id)
            continue
        if balance == 0:
            continue
        exists = db.scalar(select(Charge.id).where(
            Charge.unit_id == unit.id, Charge.type == ChargeType.OPENING_BALANCE,
            Charge.status != ChargeStatus.CANCELLED).limit(1))
        if exists is not None:
            continue
        charge = Charge(building_id=building_id, unit_id=unit.id, period=period, type=ChargeType.OPENING_BALANCE,
                        amount_agorot=balance, due_date=as_of, status=ChargeStatus.OPEN,
                        description="יתרת חוב מתקופה קודמת")
        db.add(charge)
        result.created.append(charge)
    db.flush()
    _apply_credits(db, [c.unit_id for c in result.created])
    return result


def cancel_charge(db: Session, charge_id: int, reason: str) -> Charge:
    """Cancel a charge that was created by mistake. Money already allocated to it goes
    back to the unit's credit and is re-applied to the other open charges."""
    from app.billing import payments

    charge = db.get(Charge, charge_id)
    if charge is None:
        raise BillingError(f"charge {charge_id} not found")
    if charge.status == ChargeStatus.CANCELLED:
        return charge
    if not (reason or "").strip():
        raise BillingError("cancelling a charge needs a reason")
    for allocation in db.scalars(select(PaymentAllocation).where(PaymentAllocation.charge_id == charge.id)):
        allocation.charge_id = None
    charge.status = ChargeStatus.CANCELLED
    db.flush()
    audit.record(db, action="charge_cancelled", entity="charges", entity_id=charge.id,
                 building_id=charge.building_id, after={"reason": reason.strip()[:300]})
    payments.apply_credits(db, charge.unit_id)
    return charge
