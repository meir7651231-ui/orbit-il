"""Building import from the Excel template (plan 4.1, step 8).

Template: app/static/building-template.xlsx (built by scripts/make_building_template.py)
with two sheets: "בניין" (field / value rows) and "דירות" (one row per unit).

Rule: validate EVERYTHING first; if there is even one error, nothing is written and
the list of errors (Hebrew, with sheet / row / column) is returned for correction.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, BinaryIO

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.models import (
    Building,
    BuildingStatus,
    BylawsType,
    FeeMethod,
    Person,
    Unit,
    UnitPerson,
    UnitRole,
)
from app.core.phones import InvalidPhone, normalize_phone

SHEET_BUILDING = "בניין"
SHEET_UNITS = "דירות"

# label in the sheet -> internal key
BUILDING_FIELDS: dict[str, str] = {
    "שם הבניין": "name",
    "כתובת (רחוב ומספר)": "address",
    "יישוב": "city",
    "גוש": "gush",
    "חלקה": "helka",
    "מספר דירות": "units_count",
    "יש מעלית (כן/לא)": "has_elevator",
    "סוג תקנון (מצוי/מוסכם)": "bylaws_type",
    "שיטת חישוב התשלום (קבוע/לפי שטח)": "fee_method",
    "שם הבנק": "bank_name",
    "מספר סניף": "bank_branch",
    "מספר חשבון הבניין": "bank_account",
    "סך שטח הדירות במ\"ר (רשות, לבקרה)": "total_area_sqm",
}
UNIT_COLUMNS: dict[str, str] = {
    "דירה": "number",
    "קומה": "floor",
    "שטח במ\"ר": "area_sqm",
    "שם בעלים": "owner_name",
    "טלפון בעלים": "owner_phone",
    "שם שוכר": "tenant_name",
    "טלפון שוכר": "tenant_phone",
    "דמי ועד חודשיים (₪)": "monthly_fee",
    "יתרת חוב פתוחה (₪)": "opening_balance",
    "הערות": "notes",
}
REQUIRED_BUILDING = ("name", "address", "city", "units_count")
MIN_UNIT_AREA, MAX_UNIT_AREA = 15.0, 500.0
AREA_TOLERANCE_PCT = 1.0

YES = {"כן", "yes", "true", "1", "y", "v", "✓"}
NO = {"לא", "no", "false", "0", "n", ""}
BYLAWS = {"מצוי": BylawsType.STANDARD, "תקנון מצוי": BylawsType.STANDARD, "standard": BylawsType.STANDARD,
          "מוסכם": BylawsType.AGREED, "תקנון מוסכם": BylawsType.AGREED, "agreed": BylawsType.AGREED}
FEE_METHODS = {"קבוע": FeeMethod.FIXED, "סכום קבוע": FeeMethod.FIXED, "fixed": FeeMethod.FIXED,
               "לפי שטח": FeeMethod.BY_AREA, "שטח": FeeMethod.BY_AREA, "by_area": FeeMethod.BY_AREA}


@dataclass
class ImportIssue:
    sheet: str
    row: int | None
    column: str | None
    message: str

    def as_dict(self) -> dict:
        return {"sheet": self.sheet, "row": self.row, "column": self.column, "message": self.message}

    def __str__(self) -> str:
        where = self.sheet + (f", שורה {self.row}" if self.row else "") + (f", עמודה \"{self.column}\"" if self.column else "")
        return f"{where}: {self.message}"


@dataclass
class ImportResult:
    ok: bool
    errors: list[ImportIssue] = field(default_factory=list)
    warnings: list[ImportIssue] = field(default_factory=list)
    building_id: int | None = None
    units_created: int = 0
    persons_created: int = 0

    def as_dict(self) -> dict:
        return {"ok": self.ok, "building_id": self.building_id, "units_created": self.units_created,
                "persons_created": self.persons_created,
                "errors": [e.as_dict() for e in self.errors], "warnings": [w.as_dict() for w in self.warnings]}


@dataclass
class ParsedWorkbook:
    building: dict[str, Any] = field(default_factory=dict)
    units: list[dict[str, Any]] = field(default_factory=list)
    errors: list[ImportIssue] = field(default_factory=list)
    warnings: list[ImportIssue] = field(default_factory=list)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _to_agorot(value: Any) -> int:
    text = _text(value).replace(",", "").replace("₪", "").strip()
    if text == "":
        return 0
    amount = Decimal(text)
    return int((amount * 100).quantize(Decimal("1")))


def _to_float(value: Any) -> float:
    return float(Decimal(_text(value).replace(",", "")))


def parse_workbook(source: str | Path | bytes | BinaryIO) -> ParsedWorkbook:
    """Read and validate the workbook. Never touches the database."""
    parsed = ParsedWorkbook()
    err = lambda sheet, row, col, msg: parsed.errors.append(ImportIssue(sheet, row, col, msg))  # noqa: E731
    warn = lambda sheet, row, col, msg: parsed.warnings.append(ImportIssue(sheet, row, col, msg))  # noqa: E731

    try:
        if isinstance(source, bytes):
            source = io.BytesIO(source)
        workbook = load_workbook(source, data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 - any unreadable file is a user error
        err("קובץ", None, None, "לא ניתן לקרוא את הקובץ. יש להעלות קובץ אקסל (xlsx) לפי התבנית.")
        return parsed
    for sheet_name in (SHEET_BUILDING, SHEET_UNITS):
        if sheet_name not in workbook.sheetnames:
            err(sheet_name, None, None, f"הגיליון \"{sheet_name}\" חסר בקובץ.")
    if parsed.errors:
        return parsed

    # ---- building sheet ------------------------------------------------------
    raw: dict[str, Any] = {}
    row_of: dict[str, int] = {}
    for index, row in enumerate(workbook[SHEET_BUILDING].iter_rows(values_only=True), start=1):
        label = _text(row[0]) if row else ""
        if label in BUILDING_FIELDS:
            raw[BUILDING_FIELDS[label]] = row[1] if len(row) > 1 else None
            row_of[BUILDING_FIELDS[label]] = index
    label_of = {key: label for label, key in BUILDING_FIELDS.items()}
    b: dict[str, Any] = {}
    for key in ("name", "address", "city", "gush", "helka", "bank_name", "bank_branch", "bank_account"):
        b[key] = _text(raw.get(key)) or None
    for key in REQUIRED_BUILDING:
        if not _text(raw.get(key)):
            err(SHEET_BUILDING, row_of.get(key), label_of[key], "שדה חובה חסר.")
    try:
        b["units_count"] = int(_to_float(raw.get("units_count"))) if _text(raw.get("units_count")) else None
        if b["units_count"] is not None and b["units_count"] <= 0:
            raise ValueError
    except (ValueError, InvalidOperation):
        b["units_count"] = None
        err(SHEET_BUILDING, row_of.get("units_count"), label_of["units_count"], "מספר הדירות חייב להיות מספר שלם חיובי.")
    elevator = _text(raw.get("has_elevator")).lower()
    if elevator in YES:
        b["has_elevator"] = True
    elif elevator in NO:
        b["has_elevator"] = False
    else:
        err(SHEET_BUILDING, row_of.get("has_elevator"), label_of["has_elevator"], "יש לכתוב כן או לא.")
    bylaws = _text(raw.get("bylaws_type")).lower() or "מצוי"
    if bylaws in BYLAWS:
        b["bylaws_type"] = BYLAWS[bylaws]
    else:
        err(SHEET_BUILDING, row_of.get("bylaws_type"), label_of["bylaws_type"], "יש לכתוב מצוי או מוסכם.")
    method = _text(raw.get("fee_method")).lower() or "קבוע"
    if method in FEE_METHODS:
        b["fee_method"] = FEE_METHODS[method]
    else:
        err(SHEET_BUILDING, row_of.get("fee_method"), label_of["fee_method"], "יש לכתוב קבוע או לפי שטח.")
    declared_area: float | None = None
    if _text(raw.get("total_area_sqm")):
        try:
            declared_area = _to_float(raw.get("total_area_sqm"))
        except (ValueError, InvalidOperation):
            err(SHEET_BUILDING, row_of.get("total_area_sqm"), label_of["total_area_sqm"], "סך השטח חייב להיות מספר.")
    parsed.building = b

    # ---- units sheet ---------------------------------------------------------
    rows = workbook[SHEET_UNITS].iter_rows(values_only=True)
    header = [_text(c) for c in next(rows, [])]
    col_index: dict[str, int] = {}
    for position, title in enumerate(header):
        if title in UNIT_COLUMNS:
            col_index[UNIT_COLUMNS[title]] = position
    for title, key in UNIT_COLUMNS.items():
        if key not in col_index and key != "notes":
            err(SHEET_UNITS, 1, title, "העמודה חסרה בשורת הכותרת.")
    if any(e.sheet == SHEET_UNITS for e in parsed.errors):
        return parsed

    seen_numbers: dict[str, int] = {}
    phone_names: dict[str, tuple[str, int]] = {}
    total_area = 0.0

    def check_phone(row_no: int, column: str, raw_phone: Any, name: str) -> str | None:
        if not _text(raw_phone):
            return None
        try:
            phone = normalize_phone(raw_phone)
        except InvalidPhone:
            err(SHEET_UNITS, row_no, column, f"מספר הטלפון \"{_text(raw_phone)}\" אינו תקין.")
            return None
        known = phone_names.get(phone)
        if known and known[0] != name:
            err(SHEET_UNITS, row_no, column,
                f"אותו מספר טלפון רשום לשני שמות שונים (\"{known[0]}\" בשורה {known[1]} ו\"{name}\").")
        phone_names.setdefault(phone, (name, row_no))
        return phone

    for row_no, row in enumerate(rows, start=2):
        get = lambda key: row[col_index[key]] if key in col_index and col_index[key] < len(row) else None  # noqa: E731, B023
        if all(_text(c) == "" for c in row):
            continue
        unit: dict[str, Any] = {"row": row_no}
        number = _text(get("number"))
        if not number:
            err(SHEET_UNITS, row_no, "דירה", "מספר הדירה חסר.")
        elif number in seen_numbers:
            err(SHEET_UNITS, row_no, "דירה", f"דירה {number} מופיעה פעמיים (גם בשורה {seen_numbers[number]}).")
        else:
            seen_numbers[number] = row_no
        unit["number"] = number
        try:
            unit["floor"] = int(_to_float(get("floor"))) if _text(get("floor")) else None
        except (ValueError, InvalidOperation):
            err(SHEET_UNITS, row_no, "קומה", "הקומה חייבת להיות מספר שלם.")
        try:
            area = _to_float(get("area_sqm"))
            if not (MIN_UNIT_AREA <= area <= MAX_UNIT_AREA):
                err(SHEET_UNITS, row_no, "שטח במ\"ר",
                    f"שטח חריג ({area:g} מ\"ר). הטווח המקובל: {MIN_UNIT_AREA:g} עד {MAX_UNIT_AREA:g} מ\"ר.")
            unit["area_sqm"] = area
            total_area += area
        except (ValueError, InvalidOperation):
            err(SHEET_UNITS, row_no, "שטח במ\"ר", "שטח הדירה חסר או אינו מספר.")
        unit["owner_name"] = _text(get("owner_name"))
        if not unit["owner_name"]:
            err(SHEET_UNITS, row_no, "שם בעלים", "שם בעל הדירה חסר.")
        unit["owner_phone"] = check_phone(row_no, "טלפון בעלים", get("owner_phone"), unit["owner_name"])
        if unit["owner_name"] and not _text(get("owner_phone")):
            warn(SHEET_UNITS, row_no, "טלפון בעלים", "אין טלפון לבעל הדירה; לא יקבל הודעות בוואטסאפ.")
        unit["tenant_name"] = _text(get("tenant_name"))
        unit["tenant_phone"] = None
        if _text(get("tenant_phone")) and not unit["tenant_name"]:
            err(SHEET_UNITS, row_no, "שם שוכר", "נרשם טלפון שוכר בלי שם שוכר.")
        elif unit["tenant_name"]:
            unit["tenant_phone"] = check_phone(row_no, "טלפון שוכר", get("tenant_phone"), unit["tenant_name"])
            if not _text(get("tenant_phone")):
                warn(SHEET_UNITS, row_no, "טלפון שוכר", "אין טלפון לשוכר; בקשות התשלום יישלחו לבעל הדירה.")
        for key, column in (("monthly_fee", "דמי ועד חודשיים (₪)"), ("opening_balance", "יתרת חוב פתוחה (₪)")):
            try:
                unit[key] = _to_agorot(get(key))
            except (InvalidOperation, ValueError):
                err(SHEET_UNITS, row_no, column, "הסכום אינו מספר.")
                unit[key] = 0
        if unit.get("monthly_fee", 0) < 0:
            err(SHEET_UNITS, row_no, "דמי ועד חודשיים (₪)", "הסכום אינו יכול להיות שלילי.")
        if b.get("fee_method") == FeeMethod.FIXED and unit.get("monthly_fee", 0) == 0:
            err(SHEET_UNITS, row_no, "דמי ועד חודשיים (₪)", "בשיטת סכום קבוע חובה למלא דמי ועד לכל דירה.")
        unit["notes"] = _text(get("notes")) or None
        parsed.units.append(unit)

    # ---- cross checks --------------------------------------------------------
    if not parsed.units:
        err(SHEET_UNITS, None, None, "לא נמצאו דירות בגיליון.")
    elif b.get("units_count") and len(parsed.units) != b["units_count"]:
        err(SHEET_UNITS, None, None,
            f"בגיליון \"{SHEET_BUILDING}\" נרשמו {b['units_count']} דירות, אבל בגיליון הדירות יש {len(parsed.units)}.")
    if declared_area is not None and parsed.units:
        tolerance = max(1.0, declared_area * AREA_TOLERANCE_PCT / 100)
        if abs(total_area - declared_area) > tolerance:
            err(SHEET_UNITS, None, "שטח במ\"ר",
                f"סכום שטחי הדירות ({total_area:g} מ\"ר) אינו תואם לסך השטח שנרשם לבניין ({declared_area:g} מ\"ר).")
    return parsed


def import_building(db: Session, source: str | Path | bytes | BinaryIO, *,
                    building_id: int | None = None) -> ImportResult:
    """Validate and import. With errors nothing is written. Without building_id a new
    building is created in status `onboarding`; with it, the existing building (which
    must have no units yet) is filled in. The caller commits."""
    parsed = parse_workbook(source)
    result = ImportResult(ok=False, errors=parsed.errors, warnings=parsed.warnings)

    building: Building | None = None
    if building_id is not None and not result.errors:
        building = db.get(Building, building_id)
        if building is None:
            result.errors.append(ImportIssue(SHEET_BUILDING, None, None, "הבניין לא נמצא במערכת."))
        elif db.scalar(select(Unit.id).where(Unit.building_id == building_id).limit(1)) is not None:
            result.errors.append(ImportIssue(SHEET_UNITS, None, None,
                                             "לבניין כבר רשומות דירות. יבוא חוזר אינו נתמך; יש לעדכן דירות ידנית."))
    if result.errors:
        return result

    data = parsed.building
    if building is None:
        building = Building(status=BuildingStatus.ONBOARDING)
        db.add(building)
    for key in ("name", "address", "city", "gush", "helka", "bank_name", "bank_branch", "bank_account",
                "units_count", "has_elevator", "bylaws_type", "fee_method"):
        if data.get(key) is not None:
            setattr(building, key, data[key])
    building.units_count = len(parsed.units)
    db.flush()

    persons_by_phone: dict[str, Person] = {}
    created_persons = 0

    def person_for(name: str, phone: str | None, row_no: int, column: str) -> Person:
        nonlocal created_persons
        if phone:
            person = persons_by_phone.get(phone) or db.scalar(select(Person).where(Person.phone_e164 == phone))
            if person is not None:
                if person.full_name != name:
                    result.warnings.append(ImportIssue(
                        SHEET_UNITS, row_no, column,
                        f"הטלפון כבר רשום במערכת על שם \"{person.full_name}\"; נעשה שימוש ברשומה הקיימת."))
                persons_by_phone[phone] = person
                return person
        person = Person(full_name=name, phone_e164=phone)
        db.add(person)
        created_persons += 1
        if phone:
            persons_by_phone[phone] = person
        return person

    for row in parsed.units:
        unit = Unit(building_id=building.id, number=row["number"], floor=row.get("floor"),
                    area_sqm=row["area_sqm"], monthly_fee_agorot=row["monthly_fee"],
                    opening_balance_agorot=row["opening_balance"], notes=row.get("notes"))
        db.add(unit)
        db.flush()
        owner = person_for(row["owner_name"], row["owner_phone"], row["row"], "טלפון בעלים")
        db.flush()
        has_tenant = bool(row["tenant_name"])
        db.add(UnitPerson(unit_id=unit.id, person_id=owner.id, role=UnitRole.OWNER, is_payer=not has_tenant))
        if has_tenant:
            tenant = person_for(row["tenant_name"], row["tenant_phone"], row["row"], "טלפון שוכר")
            db.flush()
            db.add(UnitPerson(unit_id=unit.id, person_id=tenant.id, role=UnitRole.TENANT, is_payer=True))
    db.flush()
    audit.record(db, action="building_imported", entity="buildings", entity_id=building.id,
                 building_id=building.id, after={"units": len(parsed.units), "persons_created": created_persons})
    result.ok = True
    result.building_id = building.id
    result.units_created = len(parsed.units)
    result.persons_created = created_persons
    return result
