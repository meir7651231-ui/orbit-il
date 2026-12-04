"""Read-mostly entry points for other packages (the WhatsApp agent of package 4, the
dashboard of package 6). They return plain dicts with integer agorot and ready-made
Hebrew amounts ("1,050.00"), never ORM rows, and they never change a charge or a
payment (plan, obstacle 7: the agent has no tool that changes money records).

Who may ask about which unit is decided by the caller from the sender's phone number
(units_of_person); every function here also checks it again when person_id is given.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common, payments, receipts, recurring
from app.billing.common import BillingError, ils
from app.core.models import Building, Charge, Payment, Receipt, Unit, UnitPerson, UnitRole
from app.core.timeutil import format_date, format_period, local_today


class NotAllowed(BillingError):
    """The person is not connected to this unit."""


def units_of_person(db: Session, person_id: int) -> list[dict]:
    """Units a person is connected to today: [{unit_id, building_id, unit_number, role, is_payer}]."""
    today = local_today()
    rows = db.execute(
        select(UnitPerson, Unit).join(Unit, Unit.id == UnitPerson.unit_id)
        .where(UnitPerson.person_id == person_id,
               (UnitPerson.from_date.is_(None)) | (UnitPerson.from_date <= today),
               (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today)).order_by(Unit.id)).all()
    return [{"unit_id": unit.id, "building_id": unit.building_id, "unit_number": unit.number,
             "role": link.role.value, "is_payer": bool(link.is_payer)} for link, unit in rows]


def _role(db: Session, unit_id: int, person_id: int | None) -> str | None:
    """None when no person is given (trusted caller); otherwise the person's role in the
    unit, or NotAllowed."""
    if person_id is None:
        return None
    for entry in units_of_person(db, person_id):
        if entry["unit_id"] == unit_id:
            return entry["role"]
    raise NotAllowed("the person is not connected to this unit")


def get_balance(db: Session, unit_id: int, person_id: int | None = None) -> dict:
    """The unit's balance and its open charges. balance_agorot > 0: the unit owes."""
    _role(db, unit_id, person_id)
    unit = common.get_unit(db, unit_id)
    balance = payments.unit_balance(db, unit.id)
    today = local_today()
    open_charges = []
    for charge in payments.open_charges(db, unit.id):
        remaining = payments.charge_balance(db, charge)
        open_charges.append({
            "charge_id": charge.id, "period": charge.period,
            "period_he": format_period(charge.period) if common.PERIOD_RE.match(charge.period or "") else charge.period,
            "type": charge.type.value, "description": charge.description,
            "amount_agorot": charge.amount_agorot, "open_agorot": remaining, "open_ils": ils(remaining),
            "due_date": charge.due_date.isoformat() if charge.due_date else None,
            "overdue": bool(charge.due_date and charge.due_date < today)})
    mandate = recurring.active_mandate(db, unit.id)
    return {"unit_id": unit.id, "unit_number": unit.number, "balance_agorot": balance, "balance_ils": ils(abs(balance)),
            "state": "debt" if balance > 0 else "credit" if balance < 0 else "settled",
            "open_charges": open_charges, "has_standing_charge": mandate is not None}


def get_payment_link(db: Session, unit_id: int, person_id: int | None = None) -> dict:
    """A payment link for the unit's whole open balance, plus the building's bank details.
    {"nothing_to_pay": True} when the unit owes nothing."""
    _role(db, unit_id, person_id)
    unit = common.get_unit(db, unit_id)
    building = db.get(Building, unit.building_id)
    balance = payments.unit_balance(db, unit.id)
    bank = {"bank_name": building.bank_name, "bank_branch": building.bank_branch, "bank_account": building.bank_account}
    if balance <= 0:
        return {"unit_id": unit.id, "nothing_to_pay": True, "balance_agorot": balance, "bank": bank}
    link = payments.payment_link(db, unit.id, amount_agorot=balance, allow_recurring=True)
    return {"unit_id": unit.id, "nothing_to_pay": False, "amount_agorot": balance, "amount_ils": ils(balance),
            "url": link.url, "link_id": link.id, "allow_recurring": True, "bank": bank}


def get_receipts(db: Session, unit_id: int, person_id: int | None = None, limit: int = 6) -> list[dict]:
    """The unit's latest receipts, newest first. An owner sees every receipt of the unit;
    a tenant sees only receipts for payments the tenant made (plan 2.3, finding 23)."""
    role = _role(db, unit_id, person_id)
    only_payer = person_id if role == UnitRole.TENANT.value else None
    out = []
    for receipt, payment in receipts.list_receipts(db, unit_id, limit=limit, payer_person_id=only_payer):
        out.append({"receipt_id": receipt.id, "number": receipt.number, "date": format_date(payment.received_at),
                    "amount_agorot": payment.amount_agorot, "amount_ils": ils(payment.amount_agorot),
                    "method": payment.method.value, "method_he": common.METHOD_HE.get(payment.method.value, ""),
                    "file_path": receipt.file_path})
    return out


def send_receipt(db: Session, receipt_id: int, unit_id: int, person_id: int) -> bool:
    """Send one receipt PDF to the person who asked for it (inside the conversation, so
    it is not a proactive message). The receipt must belong to the unit and the person
    must be allowed to see it. Returns False when the person has no phone."""
    allowed = {r["receipt_id"] for r in get_receipts(db, unit_id, person_id, limit=1000)}
    if receipt_id not in allowed:
        raise NotAllowed("the receipt does not belong to this person's unit")
    receipt = db.get(Receipt, receipt_id)
    return receipts.send_receipt(db, receipt, proactive=False, to_person_id=person_id) is not None


def get_payment_status(db: Session, unit_id: int, person_id: int | None = None, period: str | None = None) -> dict:
    """Was this month (or `period`) paid, and what was the last payment?"""
    _role(db, unit_id, person_id)
    unit = common.get_unit(db, unit_id)
    period = common.check_period(period) if period else to_local_period()
    charged = paid = 0
    for charge in db.scalars(select(Charge).where(Charge.unit_id == unit.id, Charge.period == period)):
        if charge.status.value == "cancelled":
            continue
        charged += charge.amount_agorot
        paid += min(payments.charge_paid(db, charge.id), charge.amount_agorot)
    if charged == 0:
        state = "not_charged"
    elif paid >= charged:
        state = "paid"
    elif paid > 0:
        state = "partial"
    else:
        state = "open"
    last = db.scalars(select(Payment).where(Payment.unit_id == unit.id, Payment.amount_agorot > 0)
                      .order_by(Payment.received_at.desc(), Payment.id.desc())).first()
    last_payment = None
    if last is not None and (person_id is None or _role(db, unit_id, person_id) == UnitRole.OWNER.value
                             or last.payer_person_id == person_id):
        last_payment = {"date": format_date(last.received_at), "amount_agorot": last.amount_agorot,
                        "amount_ils": ils(last.amount_agorot), "method": last.method.value,
                        "method_he": common.METHOD_HE.get(last.method.value, ""),
                        "reversed": payments.find_reversal(db, last.id) is not None}
    balance = payments.unit_balance(db, unit.id)
    return {"unit_id": unit.id, "period": period, "period_he": format_period(period), "state": state,
            "charged_agorot": charged, "paid_agorot": paid, "open_agorot": charged - paid,
            "open_ils": ils(charged - paid), "last_payment": last_payment,
            "balance_agorot": balance, "has_standing_charge": recurring.active_mandate(db, unit.id) is not None}


def to_local_period() -> str:
    today = local_today()
    return f"{today.year:04d}-{today.month:02d}"

