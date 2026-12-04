"""Master data (package 9): the writes behind the screens that maintain a building after the
Excel import. Buildings, units, people, committee members, vendors, recurring tasks.

The route modules (routes_setup.py, routes_admin_setup.py) decide WHO may do what; the
functions here validate the input and write. None of them commits. Each raises
MasterDataError with a Hebrew sentence that the screen shows as it is.

What the rules protect:

- Debt belongs to the UNIT, never to a person (charges, payments and debt cases carry
  unit_id). Moving a tenant out and another in therefore touches only unit_persons: the
  ledger rows, the balance and an open debt case stay where they are. The link of the
  person who left is kept with its to_date (history).
- A changed monthly fee is only a new value of units.monthly_fee_agorot. Charges are
  created from it month by month (app.billing.charges.create_monthly_charges never
  rewrites an existing charge), so charges that already exist keep their amount.
- A phone number is the login and the WhatsApp identity of a person. Changing it revokes
  the person's open dashboard sessions and any pending login code, moves the person's
  conversation and still-queued messages to the new number, and is audited.
- "הסר" is the resident's own choice: a screen may switch a person to essential messages
  only, never back.
- A building is never left without a committee member who may approve (plan obstacle 15).

Audit: Building and Unit are audited automatically (models.__audited__). The other tables
here are not, so every change is written with audit.record(); entries about a person use
entity "persons", which the anonymisation of a closed building scrubs.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, debt, payments, recurring
from app.billing.common import BillingError
from app.core import audit, auth
from app.core.models import (
    Building,
    BuildingStatus,
    BuildingVendor,
    BylawsType,
    Charge,
    ChargeStatus,
    ChargeType,
    CommitteeMember,
    CommitteeRole,
    CommsLevel,
    Conversation,
    FeeMethod,
    Outbox,
    OutboxStatus,
    Person,
    RecurringTask,
    Trade,
    Unit,
    UnitPerson,
    UnitRole,
    User,
    UserRole,
    Vendor,
)
from app.core.phones import InvalidPhone, normalize_phone
from app.core.timeutil import local_today, period_of
from app.dispatch import recurring as recurring_tasks

MAX_MONTHLY_FEE_AGOROT = 5_000_000          # 50,000 ₪: catches a sum typed in agorot
MAX_LIMIT_AGOROT = 100_000_000              # 1,000,000 ₪
EMERGENCY_KEYS = ("elevator_rescue", "gas_company", "electric_company", "water", "municipality")
NO_APPROVER = ("אי אפשר להשאיר את הבניין בלי חבר נציגות שרשאי לאשר. קודם מוסיפים חבר נציגות אחר עם הרשאת אישור, "
               "ורק אחר כך מסירים את החבר הזה או מבטלים את ההרשאה שלו.")
ONLY_ADMIN_PERSON = "את הפרטים של האדם הזה מעדכן רק מנהל החברה: "


class MasterDataError(ValueError):
    """The input was refused. The message is Hebrew and is shown on the screen."""


# ----------------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------------
def text_of(value: object, limit: int, what: str = "", *, required: bool = False) -> str | None:
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip()
    if not cleaned:
        if required:
            raise MasterDataError(f"חובה למלא: {what}.")
        return None
    if len(cleaned) > limit:
        raise MasterDataError(f"{what}: הטקסט ארוך מדי (עד {limit} תווים).")
    return cleaned


def long_text(value: object, limit: int = 2000) -> str | None:
    cleaned = str(value or "").strip()
    return cleaned[:limit] or None


def money(value: object, what: str, *, required: bool = False, allow_zero: bool = True,
          maximum: int = MAX_LIMIT_AGOROT) -> int | None:
    """Shekels typed in a form -> agorot. Never negative."""
    if str(value or "").strip() == "":
        if required:
            raise MasterDataError(f"חובה למלא: {what}.")
        return None
    try:
        agorot = common.to_agorot(str(value))
    except (BillingError, ArithmeticError) as exc:
        raise MasterDataError(f"{what}: הסכום אינו תקין. יש להקליד מספר, למשל 350 או 350.50.") from exc
    if agorot < 0:
        raise MasterDataError(f"{what}: הסכום אינו יכול להיות שלילי.")
    if agorot == 0 and not allow_zero:
        raise MasterDataError(f"{what}: הסכום חייב להיות גדול מאפס.")
    if agorot > maximum:
        raise MasterDataError(f"{what}: הסכום גבוה מדי ({common.ils(agorot)} ₪). נא לבדוק שהוקלד בשקלים.")
    return agorot


def whole(value: object, what: str, low: int, high: int, *, required: bool = False) -> int | None:
    raw = str(value or "").strip()
    if raw == "":
        if required:
            raise MasterDataError(f"חובה למלא: {what}.")
        return None
    if not re.fullmatch(r"-?\d{1,6}", raw):
        raise MasterDataError(f"{what}: יש להקליד מספר שלם.")
    number = int(raw)
    if not low <= number <= high:
        raise MasterDataError(f"{what}: המספר צריך להיות בין {low} ל-{high}.")
    return number


def day(value: object, what: str, *, required: bool = False) -> date | None:
    raw = str(value or "").strip()
    if raw == "":
        if required:
            raise MasterDataError(f"חובה למלא: {what}.")
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise MasterDataError(f"{what}: התאריך אינו תקין.") from exc


def phone_of(value: object, what: str = "מספר הטלפון", *, required: bool = False) -> str | None:
    raw = str(value or "").strip()
    if raw == "":
        if required:
            raise MasterDataError(f"חובה למלא: {what}.")
        return None
    try:
        return normalize_phone(raw)
    except InvalidPhone as exc:
        raise MasterDataError(f"{what} אינו תקין. יש להקליד מספר ישראלי, למשל 050-1234567.") from exc


def email_of(value: object) -> str | None:
    raw = str(value or "").strip()
    if raw == "":
        return None
    if len(raw) > 200 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", raw):
        raise MasterDataError("כתובת הדואר האלקטרוני אינה תקינה.")
    return raw


def area_of(value: object, *, required: bool = False) -> float | None:
    raw = str(value or "").strip().replace(",", ".")
    if raw == "":
        if required:
            raise MasterDataError("חובה למלא: שטח במ\"ר (הבניין מחויב לפי שטח).")
        return None
    if not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", raw):
        raise MasterDataError("שטח הדירה: יש להקליד מספר, למשל 82 או 82.5.")
    area = float(raw)
    if not 0 < area <= 2000:
        raise MasterDataError("שטח הדירה צריך להיות בין 1 ל-2,000 מ\"ר.")
    return area


def choice(value: object, enum_class, what: str):
    try:
        return enum_class(str(value or "").strip())
    except ValueError as exc:
        raise MasterDataError(f"{what}: הערך אינו תקין.") from exc


def flag(value: object) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "yes", "true")


def _log(db: Session, action: str, entity: str, entity_id: int | None, building_id: int | None,
         before: dict | None = None, after: dict | None = None) -> None:
    audit.record(db, action=action, entity=entity, entity_id=entity_id, building_id=building_id, before=before, after=after)


def _diff(before: dict, after: dict) -> tuple[dict, dict]:
    changed = [key for key in after if before.get(key) != after[key]]
    return {k: before.get(k) for k in changed}, {k: after[k] for k in changed}


# ----------------------------------------------------------------------------
# Buildings
# ----------------------------------------------------------------------------
BUILDING_TEXT_FIELDS = (("name", 200, "שם הבניין", True), ("address", 300, "כתובת", True), ("city", 100, "עיר", True),
                        ("gush", 20, "גוש", False), ("helka", 20, "חלקה", False), ("bank_name", 100, "שם הבנק", False),
                        ("bank_branch", 20, "סניף", False), ("bank_account", 40, "מספר החשבון", False),
                        ("payment_provider_account_ref", 200, "מזהה חשבון הסליקה", False))


def building_form_values(building: Building | None) -> dict:
    """What the building form shows: the stored values as the strings a person types."""
    if building is None:
        defaults = Building()
        return {"name": "", "address": "", "city": "", "gush": "", "helka": "", "has_elevator": False,
                "bylaws_type": "standard", "fee_method": "fixed", "monthly_budget": "", "bank_name": "", "bank_branch": "",
                "bank_account": "", "payment_provider_account_ref": "", "instant_limit": "500", "quotes_limit": "3000",
                "emergency_limit": "1500", "late_interest_basis": "", "main_water_valve_note": "",
                "fee_per_unit": _plain(defaults.fee_per_unit_agorot or 3_900), "min_fee": _plain(defaults.min_fee_agorot or 59_000),
                "free_until": "", "opening_bank_balance": "", **dict.fromkeys(EMERGENCY_KEYS, "")}
    numbers = building.emergency_numbers_json or {}
    return {
        "name": building.name, "address": building.address, "city": building.city, "gush": building.gush or "",
        "helka": building.helka or "", "has_elevator": bool(building.has_elevator), "bylaws_type": building.bylaws_type.value,
        "fee_method": building.fee_method.value, "monthly_budget": _plain(building.monthly_budget_agorot),
        "bank_name": building.bank_name or "", "bank_branch": building.bank_branch or "", "bank_account": building.bank_account or "",
        "payment_provider_account_ref": building.payment_provider_account_ref or "",
        "instant_limit": _plain(building.instant_limit_agorot), "quotes_limit": _plain(building.quotes_limit_agorot),
        "emergency_limit": _plain(building.emergency_limit_agorot), "late_interest_basis": building.late_interest_basis or "",
        "main_water_valve_note": building.main_water_valve_note or "", "fee_per_unit": _plain(building.fee_per_unit_agorot),
        "min_fee": _plain(building.min_fee_agorot), "free_until": building.free_until.isoformat() if building.free_until else "",
        "opening_bank_balance": _plain(building.opening_bank_balance_agorot),
        **{key: str(numbers.get(key) or "") for key in EMERGENCY_KEYS}}


def _plain(agorot: int | None) -> str:
    """Agorot -> what a person types in a money field: '350' or '350.50'."""
    if agorot is None:
        return ""
    shekels, rest = divmod(abs(int(agorot)), 100)
    return ("-" if agorot < 0 else "") + (f"{shekels}.{rest:02d}" if rest else str(shekels))


def opening_balance_editable(db: Session, building: Building | None) -> bool:
    """The bank balance before the first statement line is fixed once a statement was loaded
    or the building went live: from then on it is part of the reconciliation."""
    from app.core.models import BankTransaction

    if building is None or building.id is None:
        return True
    if building.status not in (BuildingStatus.LEAD, BuildingStatus.ONBOARDING):
        return False
    return db.scalar(select(BankTransaction.id).where(BankTransaction.building_id == building.id).limit(1)) is None


def save_building(db: Session, building: Building | None, form: dict) -> Building:
    """Create (building is None) or update a building from the form. The status, the start
    date and the end dates are NOT set here: activation and offboarding own them."""
    values: dict = {}
    for key, limit, label, required in BUILDING_TEXT_FIELDS:
        values[key] = text_of(form.get(key), limit, label, required=required)
    values["has_elevator"] = flag(form.get("has_elevator"))
    values["bylaws_type"] = choice(form.get("bylaws_type") or "standard", BylawsType, "סוג התקנון")
    values["fee_method"] = choice(form.get("fee_method") or "fixed", FeeMethod, "שיטת החיוב")
    values["monthly_budget_agorot"] = money(form.get("monthly_budget"), "התקציב החודשי של הבניין", allow_zero=False)
    values["instant_limit_agorot"] = money(form.get("instant_limit"), "תקרה לאישור מיידי", required=True)
    values["quotes_limit_agorot"] = money(form.get("quotes_limit"), "תקרה שמעליה נדרשות שלוש הצעות", required=True)
    values["emergency_limit_agorot"] = money(form.get("emergency_limit"), "תקרה לטיפול חירום", required=True)
    if values["instant_limit_agorot"] > values["quotes_limit_agorot"]:
        raise MasterDataError("התקרה לאישור מיידי אינה יכולה להיות גבוהה מהתקרה שמעליה נדרשות שלוש הצעות מחיר.")
    values["fee_per_unit_agorot"] = money(form.get("fee_per_unit"), "דמי ניהול לדירה", required=True, maximum=MAX_MONTHLY_FEE_AGOROT)
    values["min_fee_agorot"] = money(form.get("min_fee"), "דמי ניהול מינימליים לבניין", required=True)
    values["late_interest_basis"] = long_text(form.get("late_interest_basis"))
    values["main_water_valve_note"] = long_text(form.get("main_water_valve_note"))
    values["free_until"] = day(form.get("free_until"), "סוף התקופה בלי דמי ניהול")
    numbers = dict((building.emergency_numbers_json if building is not None else None) or {})
    for key in EMERGENCY_KEYS:
        number = str(form.get(key) or "").strip()
        if number and not re.fullmatch(r"[\d*+\- ]{3,20}", number):
            raise MasterDataError("מספרי החירום: מותר להקליד ספרות, מקף וכוכבית בלבד.")
        if number:
            numbers[key] = number
        else:
            numbers.pop(key, None)
    values["emergency_numbers_json"] = numbers or None

    if values["fee_method"] == FeeMethod.BY_AREA and building is not None and building.id is not None:
        without_area = [u.number for u in _units(db, building.id, active_only=True) if not u.area_sqm or u.area_sqm <= 0]
        if without_area:
            raise MasterDataError("אי אפשר לעבור לחיוב לפי שטח: לדירות האלה לא רשום שטח: " + ", ".join(without_area[:12]) + ".")
    if opening_balance_editable(db, building):
        raw = str(form.get("opening_bank_balance") or "").strip()
        try:
            values["opening_bank_balance_agorot"] = common.to_agorot(raw) if raw else None
        except (BillingError, ArithmeticError) as exc:
            raise MasterDataError("יתרת הפתיחה בבנק: הסכום אינו תקין.") from exc

    creating = building is None
    if creating:
        building = Building(status=BuildingStatus.ONBOARDING, units_count=0)
        db.add(building)
    for key, value in values.items():
        current = getattr(building, key, None)
        if getattr(current, "value", current) != getattr(value, "value", value) or creating:
            setattr(building, key, value)
    db.flush()                      # Building is audited automatically: the row change is in audit_log
    if creating:
        _log(db, "building_created", "buildings", building.id, building.id, after={"how": "screen"})
    return building


def _units(db: Session, building_id: int, *, active_only: bool = False) -> list[Unit]:
    stmt = select(Unit).where(Unit.building_id == building_id)
    if active_only:
        stmt = stmt.where(Unit.active.is_(True))
    return sorted(db.scalars(stmt), key=lambda u: unit_sort_key(u.number))


def unit_sort_key(number: str) -> tuple:
    match = re.match(r"\d+", number or "")
    return (0, int(match.group(0)), number) if match else (1, 0, number or "")


def sync_units_count(db: Session, building: Building) -> int:
    """buildings.units_count is what the agreement and the resident agent quote: units in use."""
    count = db.scalar(select(func.count()).select_from(Unit).where(Unit.building_id == building.id, Unit.active.is_(True))) or 0
    if building.units_count != count:
        building.units_count = count
    return count


# ----------------------------------------------------------------------------
# Units
# ----------------------------------------------------------------------------
def _unit_number(db: Session, building_id: int, raw: object, *, except_unit_id: int | None = None) -> str:
    number = text_of(raw, 20, "מספר הדירה", required=True)
    taken = db.scalars(select(Unit).where(Unit.building_id == building_id)).all()
    for other in taken:
        if other.id != except_unit_id and other.number.strip().casefold() == number.casefold():
            raise MasterDataError(f"בבניין כבר רשומה דירה {other.number}" + ("" if other.active else " (לא בשימוש)") + ". מספר דירה אינו יכול לחזור.")
    return number


def add_unit(db: Session, building: Building, form: dict, *, by_admin: bool) -> Unit:
    """A new unit with its first owner. No charge is created here: the unit joins the next
    monthly run (in an active building), or the activation (in a building being onboarded)."""
    number = _unit_number(db, building.id, form.get("number"))
    by_area = building.fee_method == FeeMethod.BY_AREA
    area = area_of(form.get("area_sqm"), required=by_area)
    fee = 0 if by_area else money(form.get("monthly_fee"), "התשלום החודשי", required=True, maximum=MAX_MONTHLY_FEE_AGOROT)
    opening = 0
    if building.status in (BuildingStatus.LEAD, BuildingStatus.ONBOARDING):
        opening = money(form.get("opening_balance"), "יתרת חוב פתוחה") or 0
    owner_name = text_of(form.get("owner_name"), 200, "שם הבעלים", required=True)
    owner_phone = phone_of(form.get("owner_phone"), "טלפון הבעלים")
    unit = Unit(building_id=building.id, number=number, floor=whole(form.get("floor"), "קומה", -5, 150), area_sqm=area,
                monthly_fee_agorot=fee, opening_balance_agorot=opening, notes=long_text(form.get("notes"), 1000), active=True)
    db.add(unit)
    db.flush()
    person, _note = resolve_person(db, building.id, owner_name, owner_phone, by_admin=by_admin)
    link = UnitPerson(unit_id=unit.id, person_id=person.id, role=UnitRole.OWNER, is_payer=True, from_date=None)
    db.add(link)
    db.flush()
    _log(db, "unit_person_added", "unit_persons", link.id, building.id,
         after={"unit_id": unit.id, "person_id": person.id, "role": "owner", "is_payer": True})
    sync_units_count(db, building)
    return unit


def update_unit(db: Session, building: Building, unit: Unit, form: dict, *, by_admin: bool) -> Unit:
    """Floor and notes: anyone who may edit. Number, area and the opening balance: the admin."""
    unit.floor = whole(form.get("floor"), "קומה", -5, 150)
    unit.notes = long_text(form.get("notes"), 1000)
    if by_admin:
        number = _unit_number(db, building.id, form.get("number"), except_unit_id=unit.id)
        if number != unit.number:
            unit.number = number
        area = area_of(form.get("area_sqm"), required=building.fee_method == FeeMethod.BY_AREA and unit.active)
        if area != unit.area_sqm:
            unit.area_sqm = area
        if building.status in (BuildingStatus.LEAD, BuildingStatus.ONBOARDING) and "opening_balance" in form:
            raw = str(form.get("opening_balance") or "").strip()
            if raw != _plain(unit.opening_balance_agorot):          # an imported credit stays unless it is retyped
                unit.opening_balance_agorot = money(raw, "יתרת חוב פתוחה") or 0
    db.flush()
    return unit


def current_month_charge(db: Session, unit: Unit) -> Charge | None:
    return db.scalars(select(Charge).where(
        Charge.unit_id == unit.id, Charge.period == period_of(local_today()), Charge.type == ChargeType.MONTHLY,
        Charge.status != ChargeStatus.CANCELLED)).first()


def change_monthly_fee(db: Session, building: Building, unit: Unit, raw_amount: object, reason: object = "") -> tuple[int, int]:
    """Set the unit's monthly fee. Returns (old, new). Existing charges are not touched:
    the new amount is used by the next charge that is created for the unit."""
    if building.fee_method == FeeMethod.BY_AREA:
        raise MasterDataError("הבניין מחויב לפי שטח: התשלום של כל דירה מחושב מהתקציב החודשי של הבניין ומשטח הדירה. "
                              "כדי לשנות אותו מעדכנים את התקציב (פרטי הבניין) או את שטח הדירה.")
    if not unit.active:
        raise MasterDataError("הדירה אינה בשימוש ואינה מחויבת.")
    new = money(raw_amount, "התשלום החודשי", required=True, maximum=MAX_MONTHLY_FEE_AGOROT)
    old = unit.monthly_fee_agorot or 0
    if new == old:
        raise MasterDataError("זה כבר התשלום החודשי של הדירה.")
    unit.monthly_fee_agorot = new
    db.flush()
    _log(db, "unit_fee_changed", "units", unit.id, building.id, before={"monthly_fee_agorot": old},
         after={"monthly_fee_agorot": new, "reason": (text_of(reason, 300, "סיבה") or ""),
                "applies": "future charges only; existing charges keep their amount"})
    return old, new


def deactivate_unit(db: Session, building: Building, unit: Unit, reason: object) -> dict:
    """Take a unit out of use. Refused while it owes or is owed money: its statement must be
    settled first, so that nothing is left hanging on a unit that no longer gets charges."""
    if not unit.active:
        raise MasterDataError("הדירה כבר אינה בשימוש.")
    why = text_of(reason, 300, "סיבת ההוצאה משימוש", required=True)
    balance = payments.unit_balance(db, unit.id)
    if balance > 0:
        raise MasterDataError(f"לדירה יש חוב פתוח של {common.ils(balance)} ₪. קודם מסדירים את החוב (תשלום או ביטול חיוב שגוי), ורק אז מוציאים אותה משימוש.")
    if balance < 0:
        raise MasterDataError(f"לדירה יש יתרת זכות של {common.ils(-balance)} ₪. קודם מחזירים או מסדירים את היתרה, ורק אז מוציאים אותה משימוש.")
    if debt.open_case(db, unit.id) is not None:
        raise MasterDataError("לדירה יש תיק חוב פתוח. קודם סוגרים אותו.")
    mandate = recurring.active_mandate(db, unit.id)
    if mandate is not None:
        recurring.cancel_mandate(db, mandate.id, "הדירה הוצאה משימוש")
    unit.active = False
    db.flush()
    count = sync_units_count(db, building)
    _log(db, "unit_deactivated", "units", unit.id, building.id,
         after={"reason": why, "mandate_cancelled": mandate is not None, "units_in_use": count})
    return {"mandate_cancelled": mandate is not None, "units_in_use": count}


def reactivate_unit(db: Session, building: Building, unit: Unit) -> int:
    if unit.active:
        raise MasterDataError("הדירה כבר בשימוש.")
    if building.fee_method == FeeMethod.BY_AREA and not (unit.area_sqm and unit.area_sqm > 0):
        raise MasterDataError("הבניין מחויב לפי שטח, ולדירה לא רשום שטח. קודם מעדכנים את השטח.")
    unit.active = True
    db.flush()
    count = sync_units_count(db, building)
    _log(db, "unit_reactivated", "units", unit.id, building.id, after={"units_in_use": count})
    return count


# ----------------------------------------------------------------------------
# People
# ----------------------------------------------------------------------------
def active_links(db: Session, unit_id: int, today: date | None = None) -> list[UnitPerson]:
    today = today or local_today()
    return list(db.scalars(select(UnitPerson).where(
        UnitPerson.unit_id == unit_id, (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today)).order_by(UnitPerson.id)))


def past_links(db: Session, unit_id: int, today: date | None = None) -> list[UnitPerson]:
    today = today or local_today()
    return list(db.scalars(select(UnitPerson).where(UnitPerson.unit_id == unit_id, UnitPerson.to_date.is_not(None),
                                                    UnitPerson.to_date < today).order_by(UnitPerson.to_date.desc(), UnitPerson.id.desc())))


def person_in_building(db: Session, person_id: int, building_id: int) -> bool:
    linked = db.scalar(select(UnitPerson.id).join(Unit, Unit.id == UnitPerson.unit_id)
                       .where(UnitPerson.person_id == person_id, Unit.building_id == building_id).limit(1))
    if linked is not None:
        return True
    return db.scalar(select(CommitteeMember.id).where(CommitteeMember.person_id == person_id,
                                                      CommitteeMember.building_id == building_id).limit(1)) is not None


def person_lock(db: Session, person: Person, building_id: int) -> str | None:
    """Why a committee user may NOT edit this person (None: may edit). The admin always may.
    A phone number is a login identity: letting one committee member retype the number of
    another member, of the company owner, or of a person of another building would hand over
    that person's access."""
    if db.scalar(select(User.id).where(User.person_id == person.id, User.role == UserRole.ADMIN)) is not None:
        return ONLY_ADMIN_PERSON + "זה משתמש של חברת הניהול."
    if db.scalar(select(CommitteeMember.id).where(CommitteeMember.person_id == person.id).limit(1)) is not None:
        return ONLY_ADMIN_PERSON + "חבר נציגות נכנס למערכת ומאשר הוצאות לפי מספר הטלפון שלו."
    elsewhere = db.scalar(select(UnitPerson.id).join(Unit, Unit.id == UnitPerson.unit_id)
                          .where(UnitPerson.person_id == person.id, Unit.building_id != building_id).limit(1))
    if elsewhere is not None:
        return ONLY_ADMIN_PERSON + "האדם רשום גם בבניין אחר."
    return None


def resolve_person(db: Session, building_id: int, full_name: str, phone: str | None, *, by_admin: bool,
                   email: str | None = None) -> tuple[Person, str]:
    """The person record for a name and a phone: an existing record when the phone is already
    in the system (as the Excel import does), a new one otherwise. Returns (person, note)."""
    if phone:
        existing = db.scalar(select(Person).where(Person.phone_e164 == phone))
        if existing is not None:
            if not by_admin and not person_in_building(db, existing.id, building_id):
                # no name is shown: the person belongs to another building
                raise MasterDataError("המספר הזה כבר רשום במערכת אצל אדם שאינו מהבניין הזה. כדי לשייך אותו לדירה יש לפנות למנהל החברה.")
            note = ""
            if existing.full_name != full_name:
                note = f"הטלפון כבר רשום במערכת על שם {existing.full_name}; נעשה שימוש ברשומה הקיימת, והשם לא שונה."
            return existing, note
    person = Person(full_name=full_name, phone_e164=phone, email=email)
    db.add(person)
    db.flush()
    _log(db, "person_created", "persons", person.id, building_id, after={"full_name": full_name, "phone_e164": phone})
    return person, ""


def update_person(db: Session, person: Person, building_id: int, form: dict) -> dict:
    """Name, phone, e-mail and message level. Returns what happened, for the message on the screen."""
    before = {"full_name": person.full_name, "phone_e164": person.phone_e164, "email": person.email,
              "comms_level": person.comms_level.value}
    full_name = text_of(form.get("full_name"), 200, "שם מלא", required=True)
    is_committee = db.scalar(select(CommitteeMember.id).where(CommitteeMember.person_id == person.id).limit(1)) is not None
    phone = phone_of(form.get("phone"), required=is_committee)
    email = email_of(form.get("email"))
    level = choice(form.get("comms_level") or person.comms_level.value, CommsLevel, "סוג ההודעות")
    if level == CommsLevel.ALL and person.comms_level == CommsLevel.ESSENTIAL_ONLY:
        raise MasterDataError("האדם הזה ביקש לקבל הודעות חובה בלבד (\"הסר\"). רק הוא עצמו יכול לחזור לקבל את כל ההודעות, "
                              "בהודעת \"הצטרף\" בוואטסאפ.")
    result = {"phone_changed": False, "sessions_revoked": False}
    old_phone = person.phone_e164
    if phone != old_phone:
        if phone is not None:
            other = db.scalar(select(Person).where(Person.phone_e164 == phone, Person.id != person.id))
            if other is not None:
                shown = f" ({other.full_name})" if person_in_building(db, other.id, building_id) else ""
                raise MasterDataError(f"המספר הזה כבר רשום במערכת על אדם אחר{shown}. מספר טלפון מזהה אדם אחד בלבד.")
        person.phone_e164 = phone
        result["phone_changed"] = True
        result["sessions_revoked"] = _phone_changed(db, person, old_phone, phone)
    person.full_name, person.email, person.comms_level = full_name, email, level
    db.flush()
    after = {"full_name": person.full_name, "phone_e164": person.phone_e164, "email": person.email,
             "comms_level": person.comms_level.value}
    changed_before, changed_after = _diff(before, after)
    if changed_after:
        _log(db, "person_updated", "persons", person.id, building_id, before=changed_before, after=changed_after)
    result["changed"] = bool(changed_after)
    return result


def _phone_changed(db: Session, person: Person, old: str | None, new: str | None) -> bool:
    """Everything that hangs on the number. Returns True when dashboard sessions were revoked."""
    revoked = False
    user = db.scalar(select(User).where(User.person_id == person.id))
    if user is not None:
        user.otp_hash, user.otp_expires_at, user.otp_attempts = None, None, 0     # a code sent to the old number is dead
        auth.revoke_sessions(db, user.id, reason="phone_changed")
        revoked = True
    if old:
        # the old number may reach somebody else from now on: it must not resume this person's conversation
        taken = new is not None and db.scalar(select(Conversation.id).where(Conversation.phone_e164 == new).limit(1)) is not None
        for conversation in db.scalars(select(Conversation).where(Conversation.phone_e164 == old)):
            if conversation.person_id in (None, person.id):
                conversation.person_id = person.id
                conversation.phone_e164 = None if (taken or new is None) else new
                taken = True
        # messages still waiting in the queue (a payment request held for the morning) follow the person
        for row in db.scalars(select(Outbox).where(Outbox.to_phone == old, Outbox.status == OutboxStatus.QUEUED)):
            if new is not None:
                row.to_phone = new
            else:
                row.status, row.last_error = OutboxStatus.FAILED, "the recipient's phone number was removed"
    return revoked


def _ensure_payer(db: Session, unit: Unit, today: date | None = None) -> None:
    """Somebody is always marked as the payer: when nobody is, the owners are (as in the import)."""
    links = active_links(db, unit.id, today)
    if links and not any(link.is_payer for link in links):
        for link in links:
            if link.role == UnitRole.OWNER:
                link.is_payer = True
    db.flush()


def add_unit_person(db: Session, building: Building, unit: Unit, form: dict, *, by_admin: bool) -> tuple[UnitPerson, str]:
    """Connect a person to a unit as an owner or a tenant, from a date."""
    role = choice(form.get("role"), UnitRole, "הקשר לדירה")
    full_name = text_of(form.get("full_name"), 200, "שם מלא", required=True)
    phone = phone_of(form.get("phone"))
    today = local_today()
    from_date = day(form.get("from_date"), "מתאריך") or today
    if from_date > today:
        raise MasterDataError("תאריך הכניסה אינו יכול להיות בעתיד. רושמים את האדם ביום שבו הוא נכנס.")
    person, note = resolve_person(db, building.id, full_name, phone, by_admin=by_admin, email=email_of(form.get("email")))
    for link in active_links(db, unit.id):
        if link.person_id == person.id and link.role == role:
            raise MasterDataError(f"{person.full_name} כבר רשום/ה בדירה הזאת בתפקיד הזה.")
    pays = flag(form.get("is_payer"))
    if pays:
        for link in active_links(db, unit.id):
            link.is_payer = False
    link = UnitPerson(unit_id=unit.id, person_id=person.id, role=role, is_payer=pays, from_date=from_date)
    db.add(link)
    db.flush()
    _ensure_payer(db, unit)
    _log(db, "unit_person_added", "unit_persons", link.id, building.id,
         after={"unit_id": unit.id, "person_id": person.id, "role": role.value, "is_payer": link.is_payer,
                "from_date": from_date.isoformat()})
    return link, note


def end_unit_link(db: Session, building: Building, unit: Unit, link: UnitPerson, raw_last_day: object) -> dict:
    """The person left the unit: the link gets its last day and stays as history. Whatever the
    unit owes stays on the unit. A standing card charge of the person who left is cancelled."""
    today = local_today()
    if link.to_date is not None and link.to_date < today:
        raise MasterDataError("האדם הזה כבר אינו רשום בדירה.")
    last_day = day(raw_last_day, "היום האחרון בדירה") or today - timedelta(days=1)
    if last_day > today:
        raise MasterDataError("היום האחרון בדירה אינו יכול להיות בעתיד. רושמים את העזיבה כשהיא קורית.")
    if link.from_date is not None and last_day < link.from_date:
        raise MasterDataError("היום האחרון בדירה אינו יכול להיות לפני יום הכניסה.")
    remaining = [other for other in active_links(db, unit.id) if other.id != link.id
                 and (other.to_date is None or other.to_date > last_day)]
    if link.role == UnitRole.OWNER and not any(other.role == UnitRole.OWNER for other in remaining):
        raise MasterDataError("לדירה חייב להיות בעלים רשום (אליו נשלחים מכתבי חוב). קודם מוסיפים את הבעלים החדשים, ורק אז מסיימים את הקודמים.")
    was_payer = link.is_payer
    link.to_date, link.is_payer = last_day, False
    mandate = recurring.active_mandate(db, unit.id)
    cancelled = False
    if mandate is not None and (mandate.person_id == link.person_id or (mandate.person_id is None and was_payer)):
        recurring.cancel_mandate(db, mandate.id, "האדם שהחיוב הקבוע רשום על שמו עזב את הדירה")
        cancelled = True
    db.flush()
    _ensure_payer(db, unit, max(today, last_day + timedelta(days=1)))
    _log(db, "unit_person_ended", "unit_persons", link.id, building.id,
         after={"unit_id": unit.id, "person_id": link.person_id, "role": link.role.value, "to_date": last_day.isoformat(),
                "was_payer": was_payer, "mandate_cancelled": cancelled,
                "unit_balance_agorot": payments.unit_balance(db, unit.id)})
    return {"mandate_cancelled": cancelled, "balance": payments.unit_balance(db, unit.id)}


def swap_tenant(db: Session, building: Building, unit: Unit, form: dict, *, by_admin: bool) -> dict:
    """One step for the common case: the tenant(s) leave, a new tenant enters. Either both
    happen or neither (the caller's transaction)."""
    today = local_today()
    last_day = day(form.get("last_day"), "היום האחרון של השוכר היוצא") or today - timedelta(days=1)
    tenants = [link for link in active_links(db, unit.id) if link.role == UnitRole.TENANT]
    if not tenants:
        raise MasterDataError("בדירה לא רשום שוכר. להוספת שוכר חדש משתמשים ב\"הוספת אדם לדירה\".")
    balance_before = payments.unit_balance(db, unit.id)
    cancelled = False
    for link in tenants:
        cancelled = end_unit_link(db, building, unit, link, last_day.isoformat())["mandate_cancelled"] or cancelled
    entry = {"role": "tenant", "full_name": form.get("full_name"), "phone": form.get("phone"), "email": form.get("email"),
             "from_date": form.get("from_date") or min(today, last_day + timedelta(days=1)).isoformat(),
             "is_payer": "1" if str(form.get("payer") or "tenant") == "tenant" else ""}
    link, note = add_unit_person(db, building, unit, entry, by_admin=by_admin)
    if link.from_date is not None and link.from_date <= last_day:
        raise MasterDataError("השוכר החדש אינו יכול להיכנס לפני שהשוכר הקודם יצא.")
    balance_after = payments.unit_balance(db, unit.id)
    if balance_after != balance_before:             # nothing here writes to the ledger; never let it pass silently
        raise RuntimeError(f"tenant swap changed the balance of unit {unit.id}")
    _log(db, "tenant_swapped", "units", unit.id, building.id,
         after={"out_person_ids": [t.person_id for t in tenants], "in_person_id": link.person_id,
                "last_day": last_day.isoformat(), "unit_balance_agorot": balance_after, "mandate_cancelled": cancelled})
    return {"link": link, "note": note, "balance": balance_after, "mandate_cancelled": cancelled}


def set_payer(db: Session, building: Building, unit: Unit, link_id: int) -> UnitPerson:
    links = active_links(db, unit.id)
    chosen = next((link for link in links if link.id == link_id), None)
    if chosen is None:
        raise MasterDataError("האדם שנבחר אינו רשום בדירה.")
    before = [link.id for link in links if link.is_payer]
    for link in links:
        link.is_payer = link.id == chosen.id
    db.flush()
    _log(db, "unit_payer_changed", "unit_persons", chosen.id, building.id, before={"payer_link_ids": before},
         after={"unit_id": unit.id, "payer_link_ids": [chosen.id], "person_id": chosen.person_id})
    return chosen


def building_people(db: Session, building_id: int, query: str = "") -> list[dict]:
    """Everybody connected to the building: [{"person", "links": [(unit, link)], "committee", "current"}]."""
    today = local_today()
    rows: dict[int, dict] = {}
    for link, unit in db.execute(select(UnitPerson, Unit).join(Unit, Unit.id == UnitPerson.unit_id)
                                 .where(Unit.building_id == building_id).order_by(UnitPerson.id)):
        row = rows.setdefault(link.person_id, {"person": link.person, "links": [], "committee": None, "current": False})
        is_current = link.to_date is None or link.to_date >= today
        row["links"].append({"unit": unit, "link": link, "current": is_current})
        row["current"] = row["current"] or is_current
    for member in db.scalars(select(CommitteeMember).where(CommitteeMember.building_id == building_id)):
        row = rows.setdefault(member.person_id, {"person": member.person, "links": [], "committee": None, "current": True})
        row["committee"], row["current"] = member, True
    needle = query.strip().casefold()
    compact = re.sub(r"[\s\-+()]", "", needle)
    digits = compact.lstrip("0") if compact.isdigit() and len(compact) >= 3 else ""      # a phone search: digits only
    out = []
    for row in rows.values():
        person = row["person"]
        if needle:
            in_name = needle in (person.full_name or "").casefold()
            in_phone = bool(digits) and digits in (person.phone_e164 or "")
            in_unit = any(needle == item["unit"].number.casefold() for item in row["links"])
            if not (in_name or in_phone or in_unit):
                continue
        out.append(row)
    out.sort(key=lambda r: (not r["current"], r["person"].full_name or ""))
    return out


# ----------------------------------------------------------------------------
# Committee
# ----------------------------------------------------------------------------
def committee_members(db: Session, building_id: int) -> list[CommitteeMember]:
    return list(db.scalars(select(CommitteeMember).where(CommitteeMember.building_id == building_id).order_by(CommitteeMember.id)))


def _approvers_left(db: Session, building_id: int, *, without_member_id: int | None = None) -> int:
    return sum(1 for member in committee_members(db, building_id) if member.can_approve and member.id != without_member_id)


def _one_chair(db: Session, building_id: int, role: CommitteeRole, *, except_member_id: int | None = None) -> None:
    if role != CommitteeRole.CHAIR:
        return
    for member in committee_members(db, building_id):
        if member.role == CommitteeRole.CHAIR and member.id != except_member_id:
            raise MasterDataError(f"לבניין כבר יש יושב/ת ראש ({member.person.full_name}). קודם משנים את התפקיד שלו/ה, ורק אז ממנים יושב ראש חדש.")


def _member_snapshot(member: CommitteeMember) -> dict:
    return {"person_id": member.person_id, "role": member.role.value, "can_approve": bool(member.can_approve),
            "is_bank_signatory": bool(member.is_bank_signatory)}


def add_committee_member(db: Session, building: Building, form: dict) -> tuple[CommitteeMember, str]:
    """A member chosen from the building's people (person_id), or a new person by name and phone."""
    role = choice(form.get("role") or "member", CommitteeRole, "התפקיד")
    note = ""
    raw_person = str(form.get("person_id") or "").strip()
    if raw_person:
        person = db.get(Person, int(raw_person)) if raw_person.isdigit() else None
        if person is None or not person_in_building(db, person.id, building.id):
            raise MasterDataError("האדם שנבחר אינו רשום בבניין הזה.")
    else:
        full_name = text_of(form.get("full_name"), 200, "שם מלא", required=True)
        person, note = resolve_person(db, building.id, full_name, phone_of(form.get("phone"), required=True), by_admin=True)
    if not person.phone_e164:
        raise MasterDataError("לחבר נציגות חייב להיות מספר טלפון נייד: כך הוא נכנס למערכת ומקבל בקשות אישור. קודם מעדכנים את הטלפון שלו.")
    if db.scalar(select(CommitteeMember.id).where(CommitteeMember.building_id == building.id, CommitteeMember.person_id == person.id)):
        raise MasterDataError(f"{person.full_name} כבר חבר/ת נציגות בבניין.")
    _one_chair(db, building.id, role)
    member = CommitteeMember(building_id=building.id, person_id=person.id, role=role, can_approve=flag(form.get("can_approve")),
                             is_bank_signatory=flag(form.get("is_bank_signatory")))
    db.add(member)
    db.flush()
    _log(db, "committee_member_added", "committee_members", member.id, building.id, after=_member_snapshot(member))
    user = db.scalar(select(User).where(User.person_id == person.id))
    if user is not None and user.role == UserRole.OWNER_VIEWER:
        user.role = UserRole.COMMITTEE
        _log(db, "user_role_changed", "users", user.id, building.id, after={"role": "committee"})
    if user is not None and not user.active:
        note = (note + " " if note else "") + "המשתמש של האדם הזה מושבת; כדי שיוכל להיכנס יש להפעיל אותו במסך \"משתמשים\"."
    return member, note


def update_committee_member(db: Session, building: Building, member: CommitteeMember, form: dict) -> CommitteeMember:
    before = _member_snapshot(member)
    role = choice(form.get("role") or member.role.value, CommitteeRole, "התפקיד")
    can_approve = flag(form.get("can_approve"))
    if member.can_approve and not can_approve and _approvers_left(db, building.id, without_member_id=member.id) == 0:
        raise MasterDataError(NO_APPROVER)
    _one_chair(db, building.id, role, except_member_id=member.id)
    member.role, member.can_approve, member.is_bank_signatory = role, can_approve, flag(form.get("is_bank_signatory"))
    db.flush()
    changed_before, changed_after = _diff(before, _member_snapshot(member))
    if changed_after:
        _log(db, "committee_member_updated", "committee_members", member.id, building.id, before=changed_before,
             after={**changed_after, "person_id": member.person_id})
    return member


def remove_committee_member(db: Session, building: Building, member: CommitteeMember) -> dict:
    """Remove a member. The person's dashboard sessions end at once; a person who is in no
    other committee goes back to being an apartment owner (or to no access at all)."""
    if member.can_approve and _approvers_left(db, building.id, without_member_id=member.id) == 0:
        raise MasterDataError(NO_APPROVER)
    snapshot = _member_snapshot(member)
    person_id = member.person_id
    db.delete(member)
    db.flush()
    _log(db, "committee_member_removed", "committee_members", member.id, building.id, before=snapshot)
    revoked = False
    user = db.scalar(select(User).where(User.person_id == person_id))
    if user is not None and user.role == UserRole.COMMITTEE:
        still_member = db.scalar(select(CommitteeMember.id).where(CommitteeMember.person_id == person_id).limit(1)) is not None
        if not still_member:
            user.role = UserRole.OWNER_VIEWER          # sees only a unit the person owns; nothing otherwise
            _log(db, "user_role_changed", "users", user.id, building.id, after={"role": "owner_viewer"})
        auth.revoke_sessions(db, user.id, reason="committee_member_removed")
        revoked = True
    return {"sessions_revoked": revoked}


# ----------------------------------------------------------------------------
# Vendors (company-wide records) and their links to a building
# ----------------------------------------------------------------------------
def vendor_form_values(vendor: Vendor | None) -> dict:
    if vendor is None:
        return {"name": "", "trade": "plumbing", "phone": "", "license_number": "", "license_expiry": "", "insurance_expiry": "",
                "night_callout": "", "available_shabbat_holidays": False}
    return {"name": vendor.name, "trade": vendor.trade.value, "phone": vendor.phone_e164 or "",
            "license_number": vendor.license_number or "",
            "license_expiry": vendor.license_expiry.isoformat() if vendor.license_expiry else "",
            "insurance_expiry": vendor.insurance_expiry.isoformat() if vendor.insurance_expiry else "",
            "night_callout": _plain(vendor.night_callout_agorot), "available_shabbat_holidays": bool(vendor.available_shabbat_holidays)}


def _vendor_snapshot(vendor: Vendor) -> dict:
    return {"name": vendor.name, "trade": vendor.trade.value, "phone_e164": vendor.phone_e164,
            "license_number": vendor.license_number,
            "license_expiry": vendor.license_expiry.isoformat() if vendor.license_expiry else None,
            "insurance_expiry": vendor.insurance_expiry.isoformat() if vendor.insurance_expiry else None,
            "night_callout_agorot": vendor.night_callout_agorot,
            "available_shabbat_holidays": bool(vendor.available_shabbat_holidays), "active": bool(vendor.active)}


def save_vendor(db: Session, vendor: Vendor | None, form: dict) -> tuple[Vendor, str]:
    name = text_of(form.get("name"), 200, "שם הספק", required=True)
    trade = choice(form.get("trade"), Trade, "תחום")
    phone = phone_of(form.get("phone"), "טלפון הספק", required=True)
    same_phone = db.scalars(select(Vendor).where(Vendor.phone_e164 == phone, Vendor.active.is_(True))).all()
    for other in same_phone:
        if vendor is None or other.id != vendor.id:
            raise MasterDataError(f"כבר קיים ספק פעיל עם המספר הזה: {other.name}. הודעות מהמספר הזה משויכות לספק אחד בלבד.")
    values = {"name": name, "trade": trade, "phone_e164": phone,
              "license_number": text_of(form.get("license_number"), 60, "מספר הרישיון"),
              "license_expiry": day(form.get("license_expiry"), "תוקף הרישיון"),
              "insurance_expiry": day(form.get("insurance_expiry"), "תוקף הביטוח"),
              "night_callout_agorot": money(form.get("night_callout"), "תעריף קריאת לילה"),
              "available_shabbat_holidays": flag(form.get("available_shabbat_holidays"))}
    note = ""
    if db.scalar(select(Person.id).where(Person.phone_e164 == phone)) is not None:
        note = "שימו לב: המספר הזה רשום גם על דייר או חבר נציגות. הודעות ממנו יזוהו כהודעות של דייר, לא של ספק."
    if vendor is None:
        vendor = Vendor(active=True, **values)
        db.add(vendor)
        db.flush()
        _log(db, "vendor_created", "vendors", vendor.id, None, after=_vendor_snapshot(vendor))
        return vendor, note
    before = _vendor_snapshot(vendor)
    for key, value in values.items():
        setattr(vendor, key, value)
    db.flush()
    changed_before, changed_after = _diff(before, _vendor_snapshot(vendor))
    if changed_after:
        _log(db, "vendor_updated", "vendors", vendor.id, None, before=changed_before, after=changed_after)
    return vendor, note


def set_vendor_active(db: Session, vendor: Vendor, active: bool) -> dict:
    """Deactivate (the vendor gets no work and no emergency calls; app.dispatch.vendor_quality) or
    reactivate. Returns where the vendor was the on-call or default vendor, so the owner can replace him."""
    if vendor.active == active:
        raise MasterDataError("הספק כבר במצב הזה.")
    if active:
        clash = db.scalars(select(Vendor).where(Vendor.phone_e164 == vendor.phone_e164, Vendor.active.is_(True),
                                                Vendor.id != vendor.id)).first()
        if clash is not None and vendor.phone_e164:
            raise MasterDataError(f"ספק פעיל אחר רשום עם אותו מספר טלפון: {clash.name}.")
    vendor.active = active
    db.flush()
    _log(db, "vendor_activated" if active else "vendor_deactivated", "vendors", vendor.id, None, after={"active": active})
    affected = []
    if not active:
        names = {b.id: b.name for b in db.scalars(select(Building))}
        for link in db.scalars(select(BuildingVendor).where(BuildingVendor.vendor_id == vendor.id)):
            if link.is_on_call or link.is_default:
                affected.append(names.get(link.building_id, ""))
    return {"buildings": sorted(set(affected))}


def building_vendor_links(db: Session, building_id: int) -> list[BuildingVendor]:
    links = list(db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id)))
    trades = [t.value for t in Trade]
    links.sort(key=lambda link: (trades.index(link.trade.value), not link.is_on_call, link.on_call_priority or 99, link.id))
    return links


def _renumber_on_call(db: Session, building_id: int, trade: Trade, *, first: BuildingVendor | None = None) -> None:
    """The on-call vendors of a trade are numbered 1..n with no gaps; `first` wins a tie."""
    links = [link for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id,
                                                                      BuildingVendor.trade == trade)) if link.is_on_call]
    links.sort(key=lambda link: (link.on_call_priority or 99, 0 if (first is not None and link.id == first.id) else 1, link.id))
    for position, link in enumerate(links, start=1):
        if link.on_call_priority != position:
            link.on_call_priority = position
    db.flush()


def _link_snapshot(link: BuildingVendor) -> dict:
    return {"vendor_id": link.vendor_id, "trade": link.trade.value, "is_default": bool(link.is_default),
            "is_on_call": bool(link.is_on_call), "on_call_priority": link.on_call_priority,
            "contract_monthly_agorot": link.contract_monthly_agorot,
            "contract_end_date": link.contract_end_date.isoformat() if link.contract_end_date else None}


def save_building_vendor(db: Session, building: Building, link: BuildingVendor | None, form: dict) -> BuildingVendor:
    """Connect a vendor to the building for a trade, or change the connection: default vendor
    of the trade, on-call for emergencies with a place in the order, a service contract."""
    if link is None:
        raw_vendor = str(form.get("vendor_id") or "")
        vendor = db.get(Vendor, int(raw_vendor)) if raw_vendor.isdigit() else None
        if vendor is None:
            raise MasterDataError("יש לבחור ספק מהרשימה.")
        if not vendor.active:
            raise MasterDataError("הספק אינו פעיל. קודם מפעילים אותו בכרטיס הספק.")
        trade = choice(form.get("trade") or vendor.trade.value, Trade, "תחום")
        if db.scalar(select(BuildingVendor.id).where(BuildingVendor.building_id == building.id, BuildingVendor.vendor_id == vendor.id,
                                                     BuildingVendor.trade == trade)) is not None:
            raise MasterDataError(f"{vendor.name} כבר משויך לבניין בתחום הזה.")
        link = BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=trade)
        before: dict | None = None
    else:
        before = _link_snapshot(link)
    old_trade = link.trade
    if before is not None and form.get("trade"):
        trade = choice(form.get("trade"), Trade, "תחום")
        if trade != link.trade and db.scalar(select(BuildingVendor.id).where(
                BuildingVendor.building_id == building.id, BuildingVendor.vendor_id == link.vendor_id,
                BuildingVendor.trade == trade, BuildingVendor.id != link.id)) is not None:
            raise MasterDataError("הספק כבר משויך לבניין בתחום הזה.")
        link.trade = trade
    link.is_default = flag(form.get("is_default"))
    link.is_on_call = flag(form.get("is_on_call"))
    link.on_call_priority = (whole(form.get("on_call_priority"), "המקום בתור הכוננים", 1, 20) or 99) if link.is_on_call else None
    link.contract_monthly_agorot = money(form.get("contract_monthly"), "תשלום חודשי לפי חוזה")
    link.contract_end_date = day(form.get("contract_end_date"), "סוף החוזה")
    if link.contract_end_date is not None and link.contract_monthly_agorot is None:
        raise MasterDataError("תאריך סוף חוזה נרשם רק כשיש חוזה שירות: יש למלא גם את התשלום החודשי (אפשר 0).")
    db.add(link)
    db.flush()
    if link.is_default:
        for other in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building.id,
                                                             BuildingVendor.trade == link.trade, BuildingVendor.id != link.id)):
            if other.is_default:
                other.is_default = False
    _renumber_on_call(db, building.id, link.trade, first=link)
    if old_trade != link.trade:
        _renumber_on_call(db, building.id, old_trade)
    after = _link_snapshot(link)
    if before is None:
        _log(db, "building_vendor_added", "building_vendors", link.id, building.id, after=after)
    else:
        changed_before, changed_after = _diff(before, after)
        if changed_after:
            _log(db, "building_vendor_updated", "building_vendors", link.id, building.id, before=changed_before,
                 after={**changed_after, "vendor_id": link.vendor_id})
    return link


def remove_building_vendor(db: Session, building: Building, link: BuildingVendor) -> int:
    """Disconnect a vendor from the building. Returns how many recurring tasks still name him."""
    snapshot, trade = _link_snapshot(link), link.trade
    still_linked = db.scalar(select(func.count()).select_from(BuildingVendor).where(
        BuildingVendor.building_id == building.id, BuildingVendor.vendor_id == link.vendor_id, BuildingVendor.id != link.id)) or 0
    tasks = 0
    if not still_linked:
        for task in db.scalars(select(RecurringTask).where(RecurringTask.building_id == building.id,
                                                           RecurringTask.vendor_id == link.vendor_id)):
            task.vendor_id = None           # the task stays; its next ticket is routed like any ticket of the trade
            tasks += 1
    db.delete(link)
    db.flush()
    _renumber_on_call(db, building.id, trade)
    _log(db, "building_vendor_removed", "building_vendors", link.id, building.id, before=snapshot,
         after={"recurring_tasks_left_without_vendor": tasks})
    return tasks


def on_call_gaps(db: Session, building_id: int) -> list[str]:
    """Trades with fewer than two usable on-call vendors (plan obstacle 8), as trade values."""
    counts = dict.fromkeys(("plumbing", "electric", "elevator", "locksmith"), 0)
    for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id, BuildingVendor.is_on_call.is_(True))):
        if link.trade.value in counts and link.vendor.active:
            counts[link.trade.value] += 1
    return [trade for trade, count in counts.items() if count < 2]


# ----------------------------------------------------------------------------
# Recurring maintenance tasks
# ----------------------------------------------------------------------------
FREQ_HE = {"DAILY": ("כל יום", "כל {n} ימים"), "WEEKLY": ("כל שבוע", "כל {n} שבועות"),
           "MONTHLY": ("כל חודש", "כל {n} חודשים"), "YEARLY": ("כל שנה", "כל {n} שנים")}
DAY_CODES = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
DAY_HE = {"SU": "א'", "MO": "ב'", "TU": "ג'", "WE": "ד'", "TH": "ה'", "FR": "ו'", "SA": "שבת"}
_PY_TO_CODE = {6: "SU", 0: "MO", 1: "TU", 2: "WE", 3: "TH", 4: "FR", 5: "SA"}


def rule_parts(rrule: str) -> dict:
    """{"freq", "interval", "days": [codes]} of a stored rule; a rule we cannot read gives empty values."""
    try:
        parsed = recurring_tasks.parse_rule(rrule)
    except recurring_tasks.RuleError:
        return {"freq": "", "interval": 1, "days": [], "valid": False}
    return {"freq": parsed["freq"], "interval": parsed["interval"], "days": [_PY_TO_CODE[d] for d in parsed["days"]], "valid": True}


def rule_he(rrule: str) -> str:
    parts = rule_parts(rrule)
    if not parts["valid"]:
        return f"כלל לא תקין ({rrule})"
    one, many = FREQ_HE[parts["freq"]]
    text = one if parts["interval"] == 1 else many.format(n=parts["interval"])
    if parts["days"]:
        text += ", בימים " + ", ".join(DAY_HE[code] for code in DAY_CODES if code in parts["days"])
    return text


def build_rule(form: dict, days: list[str]) -> str:
    freq = str(form.get("freq") or "").upper()
    if freq not in FREQ_HE:
        raise MasterDataError("יש לבחור תדירות.")
    interval = whole(form.get("interval") or "1", "כל כמה", 1, 99, required=True)
    rule = f"FREQ={freq}" + (f";INTERVAL={interval}" if interval != 1 else "")
    chosen = [code for code in DAY_CODES if code in {str(d).upper() for d in days}]
    if chosen and freq == "WEEKLY":
        rule += ";BYDAY=" + ",".join(chosen)
    try:
        recurring_tasks.parse_rule(rule)
    except recurring_tasks.RuleError as exc:
        raise MasterDataError("התדירות שנבחרה אינה נתמכת.") from exc
    return rule


def _task_snapshot(task: RecurringTask) -> dict:
    return {"title": task.title, "trade": task.trade.value if task.trade else None, "vendor_id": task.vendor_id,
            "rrule": task.rrule, "next_due": task.next_due.isoformat() if task.next_due else None, "paused": bool(task.paused)}


def save_task(db: Session, building: Building, task: RecurringTask | None, form: dict, days: list[str]) -> RecurringTask:
    title = text_of(form.get("title"), 200, "שם המשימה", required=True)
    trade = choice(form.get("trade"), Trade, "תחום") if str(form.get("trade") or "").strip() else None
    vendor_id = None
    raw_vendor = str(form.get("vendor_id") or "").strip()
    if raw_vendor:
        linked = {link.vendor_id for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building.id))}
        if not raw_vendor.isdigit() or int(raw_vendor) not in linked:
            raise MasterDataError("אפשר לבחור רק ספק שמשויך לבניין הזה.")
        vendor_id = int(raw_vendor)
    rule = build_rule(form, days)
    next_due = day(form.get("next_due"), "המועד הבא", required=True)
    today = local_today()
    if next_due < today and (task is None or task.next_due != next_due):
        raise MasterDataError("המועד הבא אינו יכול להיות בעבר.")
    if next_due > today + timedelta(days=366 * 3):
        raise MasterDataError("המועד הבא רחוק מדי. נא לבדוק את השנה.")
    before = _task_snapshot(task) if task is not None else None
    if task is None:
        task = RecurringTask(building_id=building.id, paused=False)
        db.add(task)
    task.title, task.trade, task.vendor_id, task.rrule, task.next_due = title, trade, vendor_id, rule, next_due
    db.flush()
    if before is None:
        _log(db, "recurring_task_added", "recurring_tasks", task.id, building.id, after=_task_snapshot(task))
    else:
        changed_before, changed_after = _diff(before, _task_snapshot(task))
        if changed_after:
            _log(db, "recurring_task_updated", "recurring_tasks", task.id, building.id, before=changed_before, after=changed_after)
    return task


def pause_task(db: Session, building: Building, task: RecurringTask) -> RecurringTask:
    if task.paused:
        raise MasterDataError("המשימה כבר מושהית.")
    task.paused = True
    db.flush()
    _log(db, "recurring_task_paused", "recurring_tasks", task.id, building.id, after={"paused": True})
    return task


def resume_task(db: Session, building: Building, task: RecurringTask) -> RecurringTask:
    """Resume. A due date that passed while the task was paused moves to the rule's next date
    from today on, so the missed visits are not opened one after another."""
    if not task.paused:
        raise MasterDataError("המשימה אינה מושהית.")
    today = local_today()
    before = task.next_due
    if task.next_due is None:
        task.next_due = today
    elif task.next_due < today:
        try:
            task.next_due = recurring_tasks.next_due_after(task.rrule, task.next_due, today - timedelta(days=1))
        except recurring_tasks.RuleError:
            task.next_due = today
    task.paused = False
    db.flush()
    _log(db, "recurring_task_resumed", "recurring_tasks", task.id, building.id,
         before={"next_due": before.isoformat() if before else None},
         after={"paused": False, "next_due": task.next_due.isoformat()})
    return task


# ----------------------------------------------------------------------------
# Going live: what the owner sees before pressing the button
# ----------------------------------------------------------------------------
def activation_checks(db: Session, building: Building) -> list[dict]:
    """[{"ok", "blocking", "text"}]: a blocking line that is not ok stops the activation."""
    from app.core.models import Agreement, AgreementType

    units = _units(db, building.id, active_only=True)
    today = local_today()
    approvers = common.committee_people(db, building.id, approvers=True)
    members = committee_members(db, building.id)
    checks = [
        {"ok": bool(approvers), "blocking": True,
         "text": f"חבר נציגות שרשאי לאשר: {', '.join(p.full_name for p in approvers)}" if approvers
         else "אין חבר נציגות שרשאי לאשר. בלי זה אי אפשר להפעיל את הבניין."},
        {"ok": bool(units), "blocking": True,
         "text": f"{len(units)} דירות רשומות" if units else "לא רשומות דירות. קודם קולטים את קובץ האקסל או מוסיפים דירות."},
    ]
    if building.fee_method == FeeMethod.BY_AREA:
        missing = [u.number for u in units if not u.area_sqm or u.area_sqm <= 0]
        checks.append({"ok": not missing, "blocking": True,
                       "text": "לכל הדירות רשום שטח (חיוב לפי שטח)" if not missing
                       else "חיוב לפי שטח, ולדירות האלה לא רשום שטח: " + ", ".join(missing[:12])})
        checks.append({"ok": building.monthly_budget_agorot is not None, "blocking": False,
                       "text": f"תקציב חודשי: {common.ils(building.monthly_budget_agorot)} ₪" if building.monthly_budget_agorot is not None
                       else "לא נרשם תקציב חודשי; יחושב כסכום התשלומים הרשומים לדירות"})
    else:
        zero = [u.number for u in units if not u.monthly_fee_agorot]
        checks.append({"ok": not zero, "blocking": False,
                       "text": "לכל הדירות רשום תשלום חודשי" if not zero
                       else "דירות בלי תשלום חודשי (לא יחויבו): " + ", ".join(zero[:12])})
    no_phone = 0
    for unit in units:
        if not any(link.person.phone_e164 for link in active_links(db, unit.id, today)):
            no_phone += 1
    checks.append({"ok": no_phone == 0, "blocking": False,
                   "text": "לכל דירה יש לפחות מספר טלפון אחד" if no_phone == 0
                   else f"{no_phone} דירות בלי אף מספר טלפון: הן לא יקבלו את הודעת הפתיחה ואת בקשות התשלום"})
    checks.append({"ok": any(m.role == CommitteeRole.CHAIR for m in members), "blocking": False,
                   "text": "נרשם יושב ראש לנציגות" if any(m.role == CommitteeRole.CHAIR for m in members)
                   else "לא נרשם יושב ראש לנציגות (נדרש למכתבי התראה לחייבים)"})
    checks.append({"ok": any(m.is_bank_signatory for m in members), "blocking": False,
                   "text": "נרשם מורשה חתימה בבנק" if any(m.is_bank_signatory for m in members)
                   else "לא נרשם מורשה חתימה בבנק (נדרש לסימון רשימת תשלומים כבוצעה)"})
    has_bank = bool(building.bank_name and building.bank_account)
    checks.append({"ok": has_bank, "blocking": False,
                   "text": "פרטי חשבון הבנק של הבניין רשומים" if has_bank else "פרטי חשבון הבנק של הבניין חסרים (מופיעים בבקשות התשלום)"})
    checks.append({"ok": bool(building.payment_provider_account_ref), "blocking": False,
                   "text": "מזהה חשבון הסליקה רשום" if building.payment_provider_account_ref
                   else "מזהה חשבון הסליקה חסר: בלי זה לא נוצרים קישורי תשלום בכרטיס אשראי"})
    checks.append({"ok": bool(building.gush and building.helka), "blocking": False,
                   "text": "גוש וחלקה רשומים" if (building.gush and building.helka) else "גוש וחלקה חסרים (נדרשים למכתבי התראה ולתיק תביעה)"})
    signed = db.scalar(select(Agreement.id).where(Agreement.building_id == building.id, Agreement.type == AgreementType.MANAGEMENT,
                                                  Agreement.signed_at.is_not(None)).limit(1)) is not None
    checks.append({"ok": signed, "blocking": False,
                   "text": "הסכם הניהול חתום ורשום" if signed else "לא רשום הסכם ניהול חתום לבניין"})
    gaps = on_call_gaps(db, building.id)
    checks.append({"ok": not gaps, "blocking": False,
                   "text": "שני כוננים לכל תחום חירום" if not gaps else "פחות משני כוננים בתחומים: " + ", ".join(
                       {"plumbing": "אינסטלציה", "electric": "חשמל", "elevator": "מעלית", "locksmith": "מנעולן"}[t] for t in gaps)})
    return checks


def paginate(items: list, page: int | None, per_page: int = 30) -> dict:
    """A page of a list, for the pager under long tables."""
    total = len(items)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page or 1), pages)
    start = (page - 1) * per_page
    return {"items": items[start:start + per_page], "page": page, "pages": pages, "total": total, "per_page": per_page,
            "first": start + 1 if total else 0, "last": min(total, start + per_page)}
