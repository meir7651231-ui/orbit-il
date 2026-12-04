"""Acceptance criterion 5: an Excel file with a bad phone, a duplicate unit or an
implausible area total returns a list of errors and writes nothing."""
from __future__ import annotations

import io

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select

from app.core import importer
from app.core import models as m
from tests.conftest import REPO, auth_headers, fresh, make_user

TEMPLATE = REPO / "app" / "static" / "building-template.xlsx"

BUILDING = {
    "שם הבניין": "הרימון 8", "כתובת (רחוב ומספר)": "הרימון 8", "יישוב": "כפר סבא", "גוש": "7600", "חלקה": "12",
    "מספר דירות": 4, "יש מעלית (כן/לא)": "כן", "סוג תקנון (מצוי/מוסכם)": "מצוי",
    "שיטת חישוב התשלום (קבוע/לפי שטח)": "קבוע", "שם הבנק": "בנק דמו", "מספר סניף": "12",
    "מספר חשבון הבניין": "445566", "סך שטח הדירות במ\"ר (רשות, לבקרה)": 340,
}
UNITS = [
    # number, floor, area, owner, owner phone, tenant, tenant phone, fee, opening balance, notes
    ["1", 1, 80, "דנה לוי", "050-1111111", None, None, 350, 0, None],
    ["2", 1, 90, "יוסי כהן", "0502222222", "טל שוכר", "052-3333333", 350, 700.5, "מושכרת"],
    ["3", 2, 80, "דנה לוי", "050-1111111", None, None, 350, None, None],
    ["4", 2, 90, "מיכל אברהם", "+972504444444", None, None, 350, 0, None],
]


def workbook_bytes(building: dict | None = None, units: list[list] | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = importer.SHEET_BUILDING
    ws.append(["שדה", "ערך"])
    for label, value in (building or BUILDING).items():
        ws.append([label, value])
    sheet = wb.create_sheet(importer.SHEET_UNITS)
    sheet.append(list(importer.UNIT_COLUMNS))
    for row in units if units is not None else UNITS:
        sheet.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def table_counts(db) -> dict[str, int]:
    fresh(db)
    return {model.__tablename__: db.scalar(select(func.count()).select_from(model))
            for model in (m.Building, m.Unit, m.Person, m.UnitPerson, m.AuditLog)}


def with_change(row_index: int, column: int, value) -> list[list]:
    units = [list(row) for row in UNITS]
    units[row_index][column] = value
    return units


def test_valid_file_is_imported(db):
    result = importer.import_building(db, workbook_bytes())
    db.commit()
    assert result.ok and result.errors == [] and result.units_created == 4
    building = db.get(m.Building, result.building_id)
    assert (building.name, building.status, building.units_count, building.has_elevator) == \
        ("הרימון 8", m.BuildingStatus.ONBOARDING, 4, True)
    assert result.persons_created == 4, "the owner of units 1 and 3 is one person"
    unit2 = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id, m.Unit.number == "2"))
    assert (unit2.monthly_fee_agorot, unit2.opening_balance_agorot, unit2.area_sqm) == (35_000, 70_050, 90.0)
    links = {(up.role, up.is_payer) for up in unit2.unit_persons}
    assert links == {(m.UnitRole.OWNER, False), (m.UnitRole.TENANT, True)}
    phones = set(db.scalars(select(m.Person.phone_e164)))
    assert phones == {"+972501111111", "+972502222222", "+972523333333", "+972504444444"}


@pytest.mark.parametrize("units,building,expected", [
    (with_change(1, 4, "050-12345"), None, "אינו תקין"),                       # bad phone
    (with_change(3, 6, "12345678901"), None, "שם שוכר"),                        # tenant phone without a name
    (with_change(2, 0, "1"), None, "מופיעה פעמיים"),                            # duplicate unit
    (None, {**BUILDING, "סך שטח הדירות במ\"ר (רשות, לבקרה)": 500}, "אינו תואם"),  # area total mismatch
    (with_change(0, 2, 9000), None, "שטח חריג"),                                # absurd unit area
    (with_change(0, 2, None), None, "שטח הדירה חסר"),
    (UNITS[:3], None, "נרשמו 4 דירות"),                                         # unit count mismatch
    (with_change(3, 4, "050-1111111"), None, "שני שמות שונים"),                 # one phone, two names
    (with_change(0, 3, None), None, "שם בעל הדירה חסר"),
    (with_change(0, 7, None), None, "חובה למלא דמי ועד"),
    (None, {**BUILDING, "שם הבניין": None}, "שדה חובה חסר"),
])
def test_invalid_file_returns_errors_and_writes_nothing(db, units, building, expected):
    before = table_counts(db)
    result = importer.import_building(db, workbook_bytes(building, units))
    db.commit()     # even a commit must have nothing to write
    assert not result.ok and result.building_id is None
    assert any(expected in str(error) for error in result.errors), [str(e) for e in result.errors]
    assert table_counts(db) == before == {"buildings": 0, "units": 0, "persons": 0, "unit_persons": 0, "audit_log": 0}


def test_all_three_criterion_errors_are_reported_together(db):
    units = with_change(1, 4, "12")
    units[2][0] = "1"
    result = importer.import_building(db, workbook_bytes({**BUILDING, "סך שטח הדירות במ\"ר (רשות, לבקרה)": 999}, units))
    text = " | ".join(str(e) for e in result.errors)
    assert "אינו תקין" in text and "מופיעה פעמיים" in text and "אינו תואם" in text
    assert all(e.row for e in result.errors if "אינו תקין" in e.message), "errors point at the row"
    assert table_counts(db)["units"] == 0


def test_unreadable_file_is_an_error_not_a_crash(db):
    result = importer.import_building(db, b"this is not an excel file")
    assert not result.ok and "לא ניתן לקרוא" in str(result.errors[0])


def test_empty_template_is_valid_xlsx_with_the_importer_headers(db):
    workbook = load_workbook(TEMPLATE)
    assert workbook.sheetnames[:2] == [importer.SHEET_BUILDING, importer.SHEET_UNITS]
    assert [c.value for c in workbook[importer.SHEET_UNITS][1]] == list(importer.UNIT_COLUMNS)
    assert [row[0].value for row in workbook[importer.SHEET_BUILDING].iter_rows(min_row=2)] == list(importer.BUILDING_FIELDS)
    result = importer.import_building(db, TEMPLATE)        # empty template: errors, no crash
    assert not result.ok and table_counts(db)["buildings"] == 0


def test_import_endpoint_admin_only_and_atomic(client, db):
    admin = make_user(db, "admin")
    db.commit()
    upload = {"file": ("building.xlsx", workbook_bytes(units=with_change(1, 4, "abc")),
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
    assert client.post("/admin/buildings/import", files=upload).status_code == 401
    bad = client.post("/admin/buildings/import", files=upload, headers=auth_headers(admin))
    assert bad.status_code == 422 and bad.json()["ok"] is False and bad.json()["errors"][0]["row"] == 3
    assert table_counts(db)["buildings"] == 0

    upload = {"file": ("building.xlsx", workbook_bytes(), "application/octet-stream")}
    good = client.post("/admin/buildings/import", files=upload, headers=auth_headers(admin))
    assert good.status_code == 201 and good.json()["units_created"] == 4
    assert table_counts(db)["units"] == 4
    # importing into a building that already has units is refused
    again = client.post(f"/api/buildings/{good.json()['building_id']}/import", files=upload, headers=auth_headers(admin))
    assert again.status_code == 422 and table_counts(db)["units"] == 4
