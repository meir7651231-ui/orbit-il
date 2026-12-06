"""Small shared helpers of the billing package: periods, money, people, HTML tables."""
from __future__ import annotations

import calendar
import math
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import db as core_db
from app.core.models import Building, BuildingStatus, CommitteeMember, Person, Unit, UnitPerson, UnitRole
from app.core.timeutil import local_today

CLEARING_FEE_CATEGORY = "עמלות סליקה"
BANK_FEE_CATEGORY = "עמלות בנק"
MANAGEMENT_FEE_CATEGORY = "דמי ניהול"
BILLABLE_STATUSES = (BuildingStatus.ACTIVE, BuildingStatus.OFFBOARDING)
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

METHOD_HE = {"card": "כרטיס אשראי", "bit": "Bit", "bank_transfer": "העברה בנקאית",
             "cash_reported": "מזומן (דווח לנציגות)", "cheque": "צ'ק"}
CHARGE_TYPE_HE = {"monthly": "תשלום חודשי", "special": "תשלום מיוחד", "opening_balance": "יתרת פתיחה",
                  "interest": "ריבית והוצאות"}


class BillingError(ValueError):
    """A business rule of the billing package was violated (nothing was written)."""


# ---- periods -----------------------------------------------------------------
def check_period(period: str) -> str:
    if not PERIOD_RE.match(period or ""):
        raise BillingError(f"period must be YYYY-MM, got {period!r}")
    return period


def period_start(period: str) -> date:
    check_period(period)
    return date(int(period[:4]), int(period[5:7]), 1)


def period_end(period: str) -> date:
    first = period_start(period)
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def add_months(d: date, months: int) -> date:
    """First day of the month `months` away from d's month."""
    index = d.year * 12 + (d.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def shift_period(period: str, months: int) -> str:
    d = add_months(period_start(period), months)
    return f"{d.year:04d}-{d.month:02d}"


# ---- money ---------------------------------------------------------------------
def div_half_up(numerator: int, denominator: int) -> int:
    """Integer division rounded half up (for non-negative numerators)."""
    if denominator <= 0:
        raise BillingError("denominator must be positive")
    if numerator < 0:
        return -div_half_up(-numerator, denominator)
    return (2 * numerator + denominator) // (2 * denominator)


PLAIN_AMOUNT_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def to_agorot(value: object) -> int:
    """'1,234.50' / '₪ 350' / 350.0 / '(120.00)' / '120.00-' -> agorot. Decimal only, no float math.
    Text must be plain ASCII digits with at most one decimal point (after the sign, the currency
    mark and thousands commas are taken off): no exponent, no underscores, no NaN or Infinity."""
    if value is None:
        raise BillingError("empty amount")
    if isinstance(value, bool):
        raise BillingError("not an amount")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):          # a spreadsheet cell: never in exponent form (1e-05), never NaN
        if not math.isfinite(value):
            raise BillingError(f"not an amount: {value!r}")
        value = format(Decimal(repr(value)), "f")
    text = str(value).strip().replace("₪", "").replace("ש\"ח", "").replace("‏", "").replace("‎", "")
    text = text.replace(",", "").replace(" ", "").replace("\xa0", "")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    if text.endswith("-"):
        negative, text = True, text[:-1]
    if text.startswith("-"):
        negative, text = not negative, text[1:]
    if text.startswith("+"):
        text = text[1:]
    # Plain digits with an optional decimal point, nothing else. Decimal() alone also takes "1e3",
    # "1_000", "NaN", "Infinity" and digits of other scripts ("٣"), and none of those is an amount a
    # person meant to type.
    if not PLAIN_AMOUNT_RE.fullmatch(text):
        raise BillingError(f"not an amount: {value!r}")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise BillingError(f"not an amount: {value!r}") from exc
    if not amount.is_finite():
        raise BillingError(f"not an amount: {value!r}")
    agorot = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -agorot if negative else agorot


def ils(agorot: int | None) -> str:
    """Agorot -> '1,234.50' (always two decimals; accounting documents)."""
    if agorot is None:
        return ""
    sign = "-" if agorot < 0 else ""
    shekels, rest = divmod(abs(int(agorot)), 100)
    return f"{sign}{shekels:,}.{rest:02d}"


def area_hundredths(area_sqm: float | int | None) -> int:
    """Unit area as an integer number of 0.01 sqm (the column stores two decimals)."""
    if area_sqm is None:
        return 0
    return int((Decimal(str(area_sqm)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def split_by_weights(total: int, weights: dict[int, int]) -> dict[int, int]:
    """Split `total` agorot by integer weights. Every share is rounded down and the whole
    remainder goes to the key with the largest weight (lowest key on a tie), so the
    shares always sum to `total` exactly (plan, package 3 criterion 1)."""
    weight_sum = sum(weights.values())
    if total < 0 or weight_sum <= 0 or any(w < 0 for w in weights.values()):
        raise BillingError("cannot split: total and weights must be non-negative and not all zero")
    shares = {key: total * weight // weight_sum for key, weight in weights.items()}
    largest = min(weights, key=lambda key: (-weights[key], key))
    shares[largest] += total - sum(shares.values())
    return shares


# ---- rows and people ---------------------------------------------------------
def write_lock(db: Session) -> None:
    """Take the write lock at the start of a transaction that numbers receipts
    (app.core.db.begin_immediate). Does nothing when the transaction already began."""
    if not db.in_transaction():
        core_db.begin_immediate(db)


def get_building(db: Session, building_id: int) -> Building:
    building = db.get(Building, building_id)
    if building is None:
        raise BillingError(f"building {building_id} not found")
    return building


def get_unit(db: Session, unit_id: int, building_id: int | None = None) -> Unit:
    unit = db.get(Unit, unit_id)
    if unit is None or (building_id is not None and unit.building_id != building_id):
        raise BillingError(f"unit {unit_id} not found" + (f" in building {building_id}" if building_id else ""))
    return unit


def billable_buildings(db: Session) -> list[Building]:
    return list(db.scalars(select(Building).where(Building.status.in_(BILLABLE_STATUSES)).order_by(Building.id)))


def unit_people(db: Session, unit_id: int, *, role: UnitRole | None = None, payer: bool = False,
                today: date | None = None) -> list[Person]:
    today = today or local_today()
    stmt = (select(Person).join(UnitPerson, UnitPerson.person_id == Person.id)
            .where(UnitPerson.unit_id == unit_id,
                   (UnitPerson.from_date.is_(None)) | (UnitPerson.from_date <= today),
                   (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))
            .order_by(UnitPerson.id))
    if role is not None:
        stmt = stmt.where(UnitPerson.role == role)
    if payer:
        stmt = stmt.where(UnitPerson.is_payer.is_(True))
    seen: dict[int, Person] = {}
    for person in db.scalars(stmt):
        seen.setdefault(person.id, person)
    return list(seen.values())


def owners_of(db: Session, unit_id: int) -> list[Person]:
    return unit_people(db, unit_id, role=UnitRole.OWNER)


def payers_of(db: Session, unit_id: int) -> list[Person]:
    """Who gets payment requests: the person(s) marked is_payer; the owners when nobody is."""
    return unit_people(db, unit_id, payer=True) or owners_of(db, unit_id)


def committee_people(db: Session, building_id: int, *, approvers: bool = False,
                     signatories: bool = False) -> list[Person]:
    stmt = (select(Person).join(CommitteeMember, CommitteeMember.person_id == Person.id)
            .where(CommitteeMember.building_id == building_id).order_by(CommitteeMember.id))
    if approvers:
        stmt = stmt.where(CommitteeMember.can_approve.is_(True))
    if signatories:
        stmt = stmt.where(CommitteeMember.is_bank_signatory.is_(True))
    return list(db.scalars(stmt))


def is_committee_approver(db: Session, building_id: int, person_id: int | None) -> bool:
    if person_id is None:
        return False
    return db.scalar(select(CommitteeMember.id).where(
        CommitteeMember.building_id == building_id, CommitteeMember.person_id == person_id,
        CommitteeMember.can_approve.is_(True))) is not None


# ---- HTML for generated PDFs ---------------------------------------------------
def html_table(headers: list[str], rows: list[list[object]]) -> str:
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def admin_people(db: Session) -> list[Person]:
    """The company's own staff (users with the admin role)."""
    from app.core.models import User, UserRole

    return list(db.scalars(select(Person).join(User, User.person_id == Person.id)
                           .where(User.role == UserRole.ADMIN, User.active.is_(True)).order_by(User.id)))
