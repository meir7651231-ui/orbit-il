"""Builds app/static/building-template.xlsx, the Excel file a committee fills in when
a building joins (plan 4.1 step 8). Run:  python scripts/make_building_template.py
The labels come from app/core/importer.py so the template and the importer never drift.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from app.core.importer import BUILDING_FIELDS, SHEET_BUILDING, SHEET_UNITS, UNIT_COLUMNS

OUT = ROOT / "app" / "static" / "building-template.xlsx"
HEADER_FILL = PatternFill("solid", fgColor="DDEBF7")

INSTRUCTIONS = [
    "איך ממלאים את הקובץ",
    "1. בגיליון \"בניין\" ממלאים את העמודה \"ערך\" בלבד. אין לשנות את שמות השדות.",
    "2. בגיליון \"דירות\" ממלאים שורה אחת לכל דירה, החל משורה 2. אין לשנות את שורת הכותרת.",
    "3. טלפון: מספר ישראלי, למשל 050-1234567. לכל אדם מספר אחד; אותו מספר לא יכול להופיע תחת שני שמות.",
    "4. שטח במ\"ר: שטח הרצפה של הדירה. הוא קובע את חלק הדירה בהצבעות ובחישוב לפי שטח.",
    "5. שוכר: ממלאים רק אם הדירה מושכרת. בקשות התשלום יישלחו לשוכר, ובעל הדירה נשאר האחראי לתשלום.",
    "6. דמי ועד חודשיים: בשקלים. בשיטת \"קבוע\" חובה למלא לכל דירה.",
    "7. יתרת חוב פתוחה: חוב של הדירה לבניין ביום ההצטרפות, בשקלים. אם אין חוב משאירים ריק או 0.",
    "8. אם יש שגיאה בקובץ, המערכת לא תקלוט דבר ותציג רשימת תיקונים. מתקנים ומעלים שוב.",
    "דוגמה לשורת דירה: 5 | 2 | 82 | דנה לוי | 050-1234567 | (ריק) | (ריק) | 350 | 0",
]


def build(path: Path = OUT) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_BUILDING
    ws.sheet_view.rightToLeft = True
    ws.append(["שדה", "ערך"])
    for label in BUILDING_FIELDS:
        ws.append([label, None])
    ws.column_dimensions["A"].width = 44
    ws.column_dimensions["B"].width = 36
    for cell in ws[1]:
        cell.font, cell.fill = Font(bold=True), HEADER_FILL

    units = wb.create_sheet(SHEET_UNITS)
    units.sheet_view.rightToLeft = True
    units.append(list(UNIT_COLUMNS))
    for index, cell in enumerate(units[1], start=1):
        cell.font, cell.fill = Font(bold=True), HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        units.column_dimensions[cell.column_letter].width = 20 if index > 3 else 10
    units.freeze_panes = "A2"
    for column in ("E", "G"):          # phone columns as text so leading zeros survive
        for row in range(2, 202):
            units[f"{column}{row}"].number_format = "@"

    help_sheet = wb.create_sheet("הוראות")
    help_sheet.sheet_view.rightToLeft = True
    for line in INSTRUCTIONS:
        help_sheet.append([line])
    help_sheet["A1"].font = Font(bold=True, size=13)
    help_sheet.column_dimensions["A"].width = 110

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


if __name__ == "__main__":
    print(build())
