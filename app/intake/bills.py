"""Bills read from e-mail: checks, duplicates, confirmation, the anomaly rule (package 10).

MONEY. This module creates an expense in exactly one place, confirm(), by calling
app.billing.expenses.record_expense: the expense is born `pending_approval` and from there
the existing approval and payment-list rules apply unchanged. Nothing here approves, pays,
or touches a supplier's bank details (the software stores none).

When is a bill recorded without a person? Only when ALL hold: MAIL_BILL_AUTO_RECORD is on,
the sender was approved and verified, a fixed parser read it (never the LLM), the confidence
is at least MAIL_BILL_MIN_CONFIDENCE, and no check below raised a question. Otherwise it
waits in the building's mail queue with the questions listed in Hebrew.

THE ANOMALY RULE ("clearly above the building's own pattern"). For one building and one
utility, take the last six confirmed bills before the new one. If there are fewer than
UTILITY_ANOMALY_MIN_HISTORY (3), nothing is judged. Compare per day of the billing period
when both sides have a period (bills cover different numbers of days), consumption when it is
printed and otherwise the amount. The new bill is anomalous when it is at least
UTILITY_ANOMALY_RATIO_PCT (150) percent of the MEDIAN of those bills. In one sentence:
"הצריכה בחשבון הזה גבוהה ב-75% מהחציון של 6 החשבונות הקודמים של הבניין (210 מ"ק לעומת 120 מ"ק)".
The median, not the average: one earlier leak must not make the next one look normal.
"""
from __future__ import annotations

from datetime import date
from fractions import Fraction
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import expenses
from app.billing.common import BillingError, ils
from app.core import audit
from app.core.config import get_settings
from app.core.models import Expense, MailSender, UtilityBill
from app.core.timeutil import format_date, local_today, utcnow
from app.intake import UNIT_HE, UTILITIES, UTILITY_HE, notify
from app.intake.parsers import ParsedBill, totals_consistent

HISTORY_BILLS = 6
FAR_ABOVE_PCT, FAR_BELOW_PCT = 250, 25          # "an amount far outside history": a question, not an alert
OPEN_STATUSES = ("pending_review", "confirmed")


class BillError(ValueError):
    """Shown to the person as it is (Hebrew)."""


def from_parsed(db: Session, building_id: int, parsed: ParsedBill, *, message_id: int | None, attachment_id: int | None,
                file_path: str | None, sha256: str | None, sender: MailSender | None) -> UtilityBill:
    utility = parsed.utility if parsed.utility != "other" or sender is None or not sender.utility else sender.utility
    bill = UtilityBill(
        building_id=building_id, message_id=message_id, attachment_id=attachment_id, source_file_path=file_path,
        file_sha256=sha256, utility=utility, supplier_name=parsed.supplier_name or (sender.label if sender else None),
        vendor_id=sender.vendor_id if sender else None, document_number=parsed.document_number,
        period_start=parsed.period_start, period_end=parsed.period_end, amount_agorot=parsed.amount_agorot,
        amount_net_agorot=parsed.amount_net_agorot, vat_agorot=parsed.vat_agorot, due_date=parsed.due_date,
        issue_date=parsed.issue_date, consumption_milli=parsed.consumption_milli, consumption_unit=parsed.consumption_unit,
        meter_number=parsed.meter_number, contract_number=parsed.contract_number, confidence=parsed.confidence,
        method=parsed.profile, status="pending_review")
    db.add(bill)
    db.flush()
    return bill


# ---- duplicates --------------------------------------------------------------------------
def _supplier_key(bill: UtilityBill) -> tuple:
    return ("vendor", bill.vendor_id) if bill.vendor_id else ("name", " ".join((bill.supplier_name or "").split()))


def find_duplicate(db: Session, bill: UtilityBill) -> UtilityBill | None:
    """An earlier bill of the building with the same file, or the same supplier and document number."""
    others = db.scalars(select(UtilityBill).where(
        UtilityBill.building_id == bill.building_id, UtilityBill.id != bill.id,
        UtilityBill.status.in_(OPEN_STATUSES)).order_by(UtilityBill.id)).all()
    for other in others:
        if bill.file_sha256 and other.file_sha256 == bill.file_sha256:
            return other
        if (bill.document_number and other.document_number == bill.document_number
                and _supplier_key(other) == _supplier_key(bill) and other.utility == bill.utility):
            return other
    return None


def expense_with_same_invoice(db: Session, bill: UtilityBill) -> Expense | None:
    if not bill.document_number:
        return None
    stmt = select(Expense).where(Expense.building_id == bill.building_id, Expense.invoice_number == bill.document_number)
    if bill.vendor_id:
        stmt = stmt.where(Expense.vendor_id == bill.vendor_id)
    if bill.expense_id:
        stmt = stmt.where(Expense.id != bill.expense_id)
    return db.scalars(stmt.order_by(Expense.id)).first()


# ---- history and the anomaly rule ----------------------------------------------------------
def history(db: Session, bill: UtilityBill, limit: int = HISTORY_BILLS) -> list[UtilityBill]:
    """The last confirmed bills of the same building and utility before this one."""
    rows = db.scalars(select(UtilityBill).where(
        UtilityBill.building_id == bill.building_id, UtilityBill.utility == bill.utility,
        UtilityBill.status == "confirmed", UtilityBill.id != bill.id)).all()
    anchor = sort_date(bill)
    rows = [row for row in rows if sort_date(row) < anchor or (sort_date(row) == anchor and row.id < (bill.id or 10**12))]
    rows.sort(key=lambda row: (sort_date(row), row.id))
    return rows[-limit:]


def sort_date(bill: UtilityBill) -> date:
    return bill.period_end or bill.issue_date or bill.due_date or (bill.created_at.date() if bill.created_at else local_today())


def _days(bill: UtilityBill) -> int | None:
    if bill.period_start and bill.period_end and bill.period_end >= bill.period_start:
        return (bill.period_end - bill.period_start).days + 1
    return None


def _measure(bill: UtilityBill, by: str, per_day: bool) -> Fraction | None:
    value = bill.consumption_milli if by == "consumption" else bill.amount_agorot
    if value is None or value <= 0:
        return None
    if not per_day:
        return Fraction(value)
    days = _days(bill)
    return Fraction(value, days) if days else None


def compare(db: Session, bill: UtilityBill) -> dict | None:
    """How this bill stands against the building's own recent bills. None: not enough history
    (or nothing comparable). Otherwise {"by", "per_day", "pct", "count", "value", "median", "sentence"}."""
    settings = get_settings()
    past = history(db, bill)
    if len(past) < settings.UTILITY_ANOMALY_MIN_HISTORY:
        return None
    for by in ("consumption", "amount"):
        if by == "consumption" and any(row.consumption_unit != bill.consumption_unit for row in past):
            continue
        for per_day in (True, False):
            mine = _measure(bill, by, per_day)
            theirs = [_measure(row, by, per_day) for row in past]
            if mine is None or any(value is None for value in theirs):
                continue
            mid = Fraction(median(theirs))
            if mid <= 0:
                continue
            pct = int(mine * 100 / mid)
            return {"by": by, "per_day": per_day, "pct": pct, "count": len(past),
                    "anomalous": pct >= settings.UTILITY_ANOMALY_RATIO_PCT,
                    "sentence": _sentence(bill, by, per_day, pct, len(past), mid)}
    return None


def _sentence(bill: UtilityBill, by: str, per_day: bool, pct: int, count: int, mid: Fraction) -> str:
    name = UTILITY_HE.get(bill.utility, bill.utility)
    days = _days(bill) or 1
    typical = mid * days if per_day else mid                     # the median, scaled to this bill's number of days
    if by == "consumption":
        unit = UNIT_HE.get(bill.consumption_unit or "", "")
        mine_text = f"{_quantity(bill.consumption_milli)} {unit}"
        typical_text = f"{_quantity(int(typical))} {unit}"
        what = "הצריכה"
    else:
        mine_text, typical_text, what = f"{ils(bill.amount_agorot)} ₪", f"{ils(int(typical))} ₪", "הסכום"
    scale = " (בהתאמה למספר הימים בתקופה)" if per_day else ""
    if pct >= 100:
        relation = f"גבוה ב-{pct - 100}%" if by == "amount" else f"גבוהה ב-{pct - 100}%"
    else:
        relation = f"נמוך ב-{100 - pct}%" if by == "amount" else f"נמוכה ב-{100 - pct}%"
    return (f"{what} בחשבון ה{name} הזה {relation} מהחציון של {count} החשבונות הקודמים של הבניין: "
            f"{mine_text} לעומת {typical_text}{scale}.")


def _quantity(milli: int | None) -> str:
    if milli is None:
        return "—"
    whole, frac = divmod(int(milli), 1000)
    return f"{whole:,}" + (f".{frac:03d}".rstrip("0") if frac else "")


# ---- checks: every question a person must look at ------------------------------------------
def overlapping(db: Session, bill: UtilityBill) -> UtilityBill | None:
    if not (bill.period_start and bill.period_end):
        return None
    for other in db.scalars(select(UtilityBill).where(
            UtilityBill.building_id == bill.building_id, UtilityBill.utility == bill.utility, UtilityBill.id != bill.id,
            UtilityBill.status.in_(OPEN_STATUSES))):
        if not (other.period_start and other.period_end):
            continue
        if bill.meter_number and other.meter_number and bill.meter_number != other.meter_number:
            continue                                   # two meters of the same utility
        if other.period_start <= bill.period_end and bill.period_start <= other.period_end:
            return other
    return None


def issues(db: Session, bill: UtilityBill, *, extra: list[str] | None = None) -> list[str]:
    out = list(extra or [])
    today = local_today()
    if bill.amount_agorot is None or bill.amount_agorot <= 0:
        out.append("לא נמצא במסמך סכום לתשלום ברור.")
    if not bill.document_number:
        out.append("לא נמצא במסמך מספר חשבונית.")
    if bill.utility not in UTILITIES:
        out.append("סוג הספק אינו ידוע.")
    if not totals_consistent(bill.amount_agorot, bill.amount_net_agorot, bill.vat_agorot):
        out.append(f"הסכומים אינם מסתדרים: לפני מע\"מ {ils(bill.amount_net_agorot)} ₪, מע\"מ {ils(bill.vat_agorot)} ₪, "
                   f"לתשלום {ils(bill.amount_agorot)} ₪.")
    if bill.period_start and bill.period_end and bill.period_start > bill.period_end:
        out.append("תאריכי התקופה הפוכים.")
    if bill.period_start and bill.period_start > today:
        out.append("תקופת החשבון מתחילה בעתיד.")
    if bill.due_date and bill.issue_date and bill.due_date < bill.issue_date:
        out.append("המועד האחרון לתשלום קודם לתאריך החשבונית.")
    other = overlapping(db, bill)
    if other is not None:
        out.append(f"התקופה חופפת לחשבון קיים של אותו ספק (חשבון {other.document_number or other.id}, "
                   f"{format_date(other.period_start)} עד {format_date(other.period_end)}).")
    expense = expense_with_same_invoice(db, bill)
    if expense is not None:
        out.append(f"כבר רשומה בבניין הוצאה עם אותו מספר חשבונית (הוצאה {expense.id}).")
    amount_view = _amount_only(db, bill)
    if amount_view is not None and (amount_view["pct"] >= FAR_ABOVE_PCT or amount_view["pct"] <= FAR_BELOW_PCT):
        out.append("הסכום רחוק מאוד מהחשבונות הקודמים של הבניין. " + amount_view["sentence"])
    return out


def _amount_only(db: Session, bill: UtilityBill) -> dict | None:
    past = history(db, bill)
    if len(past) < get_settings().UTILITY_ANOMALY_MIN_HISTORY:
        return None
    for per_day in (True, False):
        mine = _measure(bill, "amount", per_day)
        theirs = [_measure(row, "amount", per_day) for row in past]
        if mine is None or any(value is None for value in theirs):
            continue
        mid = Fraction(median(theirs))
        if mid > 0:
            pct = int(mine * 100 / mid)
            return {"pct": pct, "sentence": _sentence(bill, "amount", per_day, pct, len(past), mid)}
    return None


def review(db: Session, bill: UtilityBill, *, trusted: bool, extra: list[str] | None = None) -> UtilityBill:
    """Run the checks on a freshly read bill and decide: duplicate, wait for a person, or
    (only when allowed) record it."""
    duplicate = find_duplicate(db, bill)
    if duplicate is not None:
        bill.status = "duplicate"
        bill.issues_json = [f"המסמך כבר התקבל (חשבון {duplicate.document_number or duplicate.id}). לא נרשם שוב."]
        db.flush()
        audit.record(db, action="utility_bill_duplicate", entity="utility_bills", entity_id=bill.id,
                     building_id=bill.building_id, after={"duplicate_of": duplicate.id})
        return bill
    found = issues(db, bill, extra=extra)
    settings = get_settings()
    if bill.method == "llm":
        found.append("המסמך נקרא בעזרת מודל שפה ולא במפענח קבוע: יש לבדוק את הנתונים מול המסמך.")
    elif bill.confidence < settings.MAIL_BILL_MIN_CONFIDENCE:
        found.append(f"רמת הביטחון בקריאה נמוכה ({bill.confidence} מתוך 100).")
    bill.issues_json = found
    db.flush()
    if not found and trusted and settings.MAIL_BILL_AUTO_RECORD:
        return confirm(db, bill, person_id=None)
    return bill


# ---- confirmation: the only place an expense is created ------------------------------------
EDITABLE = ("utility", "supplier_name", "document_number", "period_start", "period_end", "amount_agorot", "amount_net_agorot",
            "vat_agorot", "due_date", "issue_date", "consumption_milli", "consumption_unit", "meter_number", "contract_number")


def correct(db: Session, bill: UtilityBill, values: dict, *, person_id: int) -> UtilityBill:
    """A person's corrections to a bill that still waits. Recorded field by field in the audit log."""
    if bill.status != "pending_review":
        raise BillError("אפשר לתקן רק חשבון שעדיין ממתין לאישור.")
    before, after = {}, {}
    for name, value in values.items():
        if name not in EDITABLE:
            continue
        if isinstance(value, str):
            value = value.strip() or None
        if getattr(bill, name) != value:
            before[name], after[name] = getattr(bill, name), value
            setattr(bill, name, value)
    if bill.utility not in UTILITIES:
        raise BillError("סוג הספק אינו מוכר.")
    if after:
        bill.method = "manual"
        bill.confidence = 100                        # a person read the document
        audit.record(db, action="utility_bill_corrected", entity="utility_bills", entity_id=bill.id, building_id=bill.building_id,
                     actor_name=f"person:{person_id}", before={k: str(v) if v is not None else None for k, v in before.items()},
                     after={k: str(v) if v is not None else None for k, v in after.items()})
    db.flush()
    return bill


def confirm(db: Session, bill: UtilityBill, *, person_id: int | None) -> UtilityBill:
    """Record the bill as an expense (pending the committee's approval, like any expense),
    with the source file as its invoice. person_id None = recorded automatically."""
    if bill.status == "confirmed":
        return bill
    if bill.status != "pending_review":
        raise BillError("אפשר לאשר רק חשבון שממתין לאישור.")
    if bill.amount_agorot is None or bill.amount_agorot <= 0:
        raise BillError("אי אפשר לרשום חשבון בלי סכום לתשלום. יש להשלים את הסכום.")
    if not (bill.document_number or bill.source_file_path):
        raise BillError("אי אפשר לרשום חשבון בלי מספר חשבונית ובלי קובץ.")
    duplicate = find_duplicate(db, bill)
    if duplicate is not None and duplicate.status == "confirmed":
        raise BillError(f"החשבון הזה כבר נרשם (חשבון {duplicate.document_number or duplicate.id}). אפשר לדחות אותו ככפול.")
    try:
        expense = expenses.record_expense(
            db, bill.building_id, category=UTILITY_HE.get(bill.utility, "אחר"), amount_agorot=bill.amount_agorot,
            vendor_id=bill.vendor_id, invoice_number=bill.document_number, invoice_file_path=bill.source_file_path,
            invoice_date=bill.issue_date or bill.period_end or local_today())
    except BillingError as exc:
        raise BillError(f"ההוצאה לא נרשמה: {exc}") from exc
    bill.status, bill.expense_id = "confirmed", expense.id
    bill.confirmed_by_person_id, bill.confirmed_at = person_id, utcnow()
    comparison = compare(db, bill)
    bill.anomaly_json = comparison
    db.flush()
    audit.record(db, action="utility_bill_confirmed", entity="utility_bills", entity_id=bill.id, building_id=bill.building_id,
                 actor_name=f"person:{person_id}" if person_id else "system",
                 after={"expense_id": expense.id, "amount_agorot": bill.amount_agorot, "document_number": bill.document_number,
                        "automatic": person_id is None, "confidence": bill.confidence, "method": bill.method})
    if comparison is not None and comparison["anomalous"]:
        alert_anomaly(db, bill, comparison)
    return bill


def reject(db: Session, bill: UtilityBill, *, person_id: int, note: str = "") -> UtilityBill:
    if bill.status != "pending_review":
        raise BillError("אפשר לדחות רק חשבון שממתין לאישור.")
    bill.status = "rejected"
    db.flush()
    audit.record(db, action="utility_bill_rejected", entity="utility_bills", entity_id=bill.id, building_id=bill.building_id,
                 actor_name=f"person:{person_id}", after={"note": note[:300]})
    return bill


def next_step_text(utility: str) -> str:
    if utility == "water":
        return ("הצעד המומלץ: בדיקת נזילה של אינסטלטור. אפשר לפתוח קריאה בלחיצה במסך \"צריכה וחשבונות\"; "
                "הקריאה תעבור במסלול הרגיל של תקרות ואישורים. אם תימצא נזילה ותתוקן, אפשר לבקש מתאגיד המים תעריף נזילה "
                "(יש מועד אחרון להגשה; כדאי לברר אותו מול התאגיד).")
    if utility == "electricity":
        return "כדאי לבדוק אם תאורה, משאבה או מעלית פועלות בלי הפסקה, ולשקול בדיקת חשמלאי."
    return "כדאי לבדוק את החשבון מול הספק."


def alert_anomaly(db: Session, bill: UtilityBill, comparison: dict) -> None:
    text = f"{comparison['sentence']} {next_step_text(bill.utility)}"
    notify.both(db, bill.building_id, "utility_anomaly", text, dedupe_key=f"anomaly:bill:{bill.id}",
                detail={"bill_id": bill.id, "pct": comparison["pct"], "by": comparison["by"]})
