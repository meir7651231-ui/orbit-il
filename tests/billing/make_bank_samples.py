"""Generates the three sample bank statements in tests/billing/samples/.

    python tests/billing/make_bank_samples.py

The same month (January 2027) of the test building of tests/billing/conftest.py, as
three banks might export it. The LAYOUTS ARE INVENTED for the tests (column names, order,
encodings and description styles that Israeli banks commonly use); they are not copies
of a real bank's export. Each file holds 24 incoming transfers from residents, of which
two cannot be identified by design (a bare family name shared by two units; a transfer
from a company nobody knows), one clearing pay-out, vendor payments and a bank fee.
"""
from __future__ import annotations

import csv
import io
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from openpyxl import Workbook  # noqa: E402

from tests.billing.conftest import FEE, OWNERS, TENANTS, VENDOR_NAMES  # noqa: E402

SAMPLES = Path(__file__).resolve().parent / "samples"
OPENING = 1_000_000                       # 10,000.00 NIS
SETTLEMENT_NET = 3 * (FEE - 610)          # three December card payments of 350 NIS, fee 6.10 each
UNIDENTIFIABLE = {14, 20}


def payer(number: int) -> str:
    return TENANTS.get(number, OWNERS[number - 1])


def description(number: int, variant: int) -> str:
    name = payer(number)
    first, last = name.split(" ", 1)
    if number == 14:
        return "העברה כהן"                                  # two units have a כהן
    if number == 20:
        return "העברה מחברת נכסי הצפון בעמ"                  # the owner paid from a company account
    style = (number + variant) % 6
    return [
        f"העברה מ{name} דירה {number}",
        f"{last} {first}",
        f"זיכוי מיידי {name}",
        f"העב' מאת {name} ד.{number}",
        f"ועד בית דירה {number}",
        f"העברה באינטרנט מ: {name} עבור: ועד בית",
    ][style]


def rows(variant: int) -> list[tuple[date, str, str, int]]:
    """(date, description, reference, signed agorot), oldest first."""
    out: list[tuple[date, str, str, int]] = []
    for number in range(1, 25):
        out.append((date(2027, 1, 2 + (number * 7) % 9), description(number, variant), f"{770000 + number * 13}", FEE))
    out += [
        (date(2027, 1, 10), "זיכוי סליקה משולם", "990001", SETTLEMENT_NET),
        (date(2027, 1, 5), f"העברה ל{VENDOR_NAMES['cleaning']}", "550001", -180_000),
        (date(2027, 1, 6), f"תשלום ל{VENDOR_NAMES['gardening']}", "550002", -60_000),
        (date(2027, 1, 7), f"הוראת קבע {VENDOR_NAMES['elevator']}", "550003", -45_000),
        (date(2027, 1, 8), "חברת החשמל לישראל", "550004", -37_500),          # no expense recorded: stays unmatched
        (date(2027, 1, 11), "עמלת פעולה בערוץ ישיר", "550005", -1_250),
    ]
    out.sort(key=lambda r: r[0])
    return out


def money(agorot: int) -> str:
    return f"{abs(agorot) // 100:,}.{abs(agorot) % 100:02d}"


def bank_a() -> bytes:
    """UTF-8 CSV, separate debit/credit columns, dd/mm/yyyy, oldest first."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["תאריך", "תיאור הפעולה", "אסמכתא", "חובה", "זכות", "יתרה בש\"ח"])
    balance = OPENING
    for day, text, reference, amount in rows(0):
        balance += amount
        writer.writerow([day.strftime("%d/%m/%Y"), text, reference, money(amount) if amount < 0 else "",
                         money(amount) if amount > 0 else "", money(balance)])
    return buffer.getvalue().encode("utf-8-sig")


def bank_b() -> bytes:
    """Excel with a title block above the header, real date and number cells, value-date
    column and a totals line at the bottom."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "תנועות בחשבון"
    sheet.append(["נציגות הבית המשותף הדקל 12"])
    sheet.append(["חשבון 000123456 סניף 045"])
    sheet.append(["תנועות לתקופה", "01/01/2027", "31/01/2027"])
    sheet.append([])
    sheet.append(["תאריך", "תאריך ערך", "תיאור", "אסמכתא", "בחובה", "בזכות", "היתרה"])
    balance = OPENING
    for day, text, reference, amount in rows(1):
        balance += amount
        sheet.append([day, day, text, int(reference), -amount / 100 if amount < 0 else None,
                      amount / 100 if amount > 0 else None, balance / 100])
    sheet.append(["סה\"כ", None, None, None, 3237.5, 9439.7, None])
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def bank_c() -> bytes:
    """Windows-1255 CSV with semicolons, one signed amount column, dd.mm.yy, newest first."""
    lines = ["תאריך;פרטים;סכום;יתרה;אסמכתה"]
    balance = OPENING
    body = []
    for day, text, reference, amount in rows(2):
        balance += amount
        sign = "-" if amount < 0 else ""
        body.append(f"{day.strftime('%d.%m.%y')};{text};{sign}{money(amount)};{money(balance)};{reference}")
    lines += reversed(body)
    return ("\r\n".join(lines) + "\r\n").encode("cp1255")


FILES = {"bank_a_debit_credit.csv": bank_a, "bank_b_title_block.xlsx": bank_b, "bank_c_signed_cp1255.csv": bank_c}

if __name__ == "__main__":
    SAMPLES.mkdir(exist_ok=True)
    for filename, build in FILES.items():
        (SAMPLES / filename).write_bytes(build())
        print("wrote", SAMPLES / filename)
