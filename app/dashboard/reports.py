"""Month close and the reports (plan 4.7; standard bylaws section 16; plan 4.8 step 4).

Every number comes from packages 3 and 5: app.billing.ledger (income, expenses, bank
reconciliation, collection, debt), app.dispatch.sla and app.dispatch.recurring. This
module only arranges them into documents.

- close_month()         the step of the 3rd of the month: blocked with a list of gaps while
                        a bank line of the month is unmatched (or the statement does not
                        reach the end of the month); otherwise two PDFs are produced:
                        the committee version (debt per unit, marked confidential) and the
                        residents' version (debt as one total, no names, no unit numbers).
- approve_and_send()    the owner's review in a building's first months (4.7 step 3).
- half_year_report()    the six-monthly financial statement of section 16(b).
- annual_pack()         January: annual report, budget proposal, invitation (ZIP).
- build_export()        the full hand-over package of plan 4.8 step 4 (ZIP).
"""
from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import handoff
from app.billing import claim_file, common, debt, ledger, notify, receipts
from app.billing.common import ils
from app.core import audit, documents, files, messaging, scheduler
from app.core.config import get_settings
from app.core.models import (
    BankTransaction,
    Building,
    BuildingVendor,
    CompanyInvoice,
    DebtAction,
    DebtCase,
    Document,
    Expense,
    ExpenseStatus,
    MonthlyReport,
    Payment,
    Person,
    Receipt,
    ReportStatus,
    Unit,
    Vendor,
)
from app.core.timeutil import format_date, format_period, local_today, period_of, to_local, utcnow
from app.dispatch import recurring as recurring_tasks
from app.dispatch import sla, tickets

T_COMMITTEE_REPORT = "committee_monthly_report"
T_OWNERS_REPORT = "building_monthly_report"
T_COMMITTEE_BLOCKED = "committee_month_close_blocked"
CONFIDENTIAL = "חסוי: לחברי הנציגות בלבד. אין להפיץ לכלל הדיירים."
INCOME_TYPE_HE = {"monthly": "תשלומים חודשיים", "special": "תשלומים מיוחדים", "opening_balance": "חובות מלפני תחילת השירות",
                  "interest": "ריבית והוצאות", "credit": "תשלומים שטרם שויכו לחיוב (יתרות זכות)"}
# The parts of section 16 of the standard bylaws that the six-monthly statement must show.
SECTION_16_HEADINGS = [
    "דין וחשבון כספי לחצי שנה",                 # 16(b)
    "הכנסות וקבלות",                             # 16(a): a receipt for every income
    "הוצאות ואסמכתאות",                          # 16(a): an invoice or receipt for every expense
    "פנקס הכנסות והוצאות",                       # 16(a): the ledger, brought to the assembly
    "חשבון הבנק על שם הבית המשותף",              # 16(d)
    "זכות העיון של בעלי הדירות",                 # 16(c)
    "שנת הכספים",                                # calendar year
]


# ----------------------------------------------------------------------------
# Links
# ----------------------------------------------------------------------------
def invoice_url(building_id: int, expense_id: int, audience: str = "committee") -> str:
    """Absolute link that downloads the voucher of one expense. The committee link needs
    a committee (or admin) login; the residents' link needs the login of an apartment owner
    of the building."""
    base = get_settings().BASE_URL.rstrip("/")
    if audience == "residents":
        return f"{base}/owner/expenses/{expense_id}/invoice"
    return f"{base}/dashboard/{building_id}/expenses/{expense_id}/invoice"


def expense_voucher(db: Session, expense: Expense) -> tuple[bytes, str]:
    """(file bytes, file name) of the voucher of an expense: the invoice file the vendor
    sent; for our own management fee the tax invoice; and when no file was attached, a
    one-page record that says so and names the reference (a clearing or bank fee has no
    invoice: its voucher is the clearing report or the bank statement)."""
    storage = files.get_storage()
    if expense.invoice_file_path and storage.exists(expense.invoice_file_path):
        suffix = "." + expense.invoice_file_path.rsplit(".", 1)[-1] if "." in expense.invoice_file_path else ".pdf"
        return storage.read(expense.invoice_file_path), f"invoice-{expense.id}{suffix.lower()}"
    if expense.category == common.MANAGEMENT_FEE_CATEGORY and expense.invoice_number:
        invoice = db.scalar(select(CompanyInvoice).where(CompanyInvoice.building_id == expense.building_id,
                                                         CompanyInvoice.provider_doc_id == expense.invoice_number))
        if invoice is not None and invoice.pdf_path and storage.exists(invoice.pdf_path):
            return storage.read(invoice.pdf_path), f"invoice-{expense.id}.pdf"
    building = db.get(Building, expense.building_id)
    vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
    if expense.category == common.CLEARING_FEE_CATEGORY:
        source = "עמלת חברת הסליקה. האסמכתה היא דוח הסליקה; העמלה מנוכה מהתשלום לפני הזיכוי לחשבון הבניין."
    elif expense.category == common.BANK_FEE_CATEGORY:
        source = "עמלת בנק. האסמכתה היא שורת החיוב בדף הבנק של חשבון הבניין."
    else:
        source = "לא צורף קובץ חשבונית להוצאה הזאת. מספר החשבונית שנרשם מופיע למטה; את המקור יש לבקש מהספק."
    paid = format_date(expense.paid_at) if expense.paid_at else "טרם שולמה"
    body = (f"<h1>אסמכתה להוצאה מספר {expense.id}</h1>"
            f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}</p>"
            + common.html_table(["פרט", "ערך"], [
                ["קטגוריה", expense.category], ["ספק", vendor.name if vendor else "—"],
                ["סכום (₪)", ils(expense.amount_agorot)], ["כולל מע\"מ", "כן" if expense.vat_included else "לא"],
                ["מספר חשבונית / אסמכתה", expense.invoice_number or "—"],
                ["תאריך החשבונית", format_date(expense.invoice_date) if expense.invoice_date else "—"],
                ["תאריך התשלום", paid]])
            + f"<p>{escape(source)}</p>")
    return documents.html_to_pdf(body, title=f"אסמכתה להוצאה {expense.id}"), f"voucher-{expense.id}.pdf"


# ----------------------------------------------------------------------------
# The data of one month
# ----------------------------------------------------------------------------
def bank_balance_at(db: Session, building_id: int, day: date) -> int:
    """The balance of the bank account at the end of `day`: opening balance + bank lines."""
    return ledger.reconcile(db, building_id, day).bank_balance_agorot


def report_data(db: Session, building_id: int, period: str) -> dict:
    """Everything the monthly report shows (plan 4.7 step 2), in agorot and plain values."""
    common.check_period(period)
    building = common.get_building(db, building_id)
    start, end = common.period_start(period), common.period_end(period)
    totals = ledger.ledger_totals(db, building_id, start, end)
    entries = ledger.ledger_entries(db, building_id, start, end)
    expense_rows = []
    for entry in entries:
        if entry.kind != "expense":
            continue
        expense = db.get(Expense, entry.expense_id)
        vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
        expense_rows.append({
            "expense_id": expense.id, "date": entry.date, "category": expense.category,
            "vendor": vendor.name if vendor else "", "invoice_number": expense.invoice_number or "",
            "amount_agorot": expense.amount_agorot, "ticket_id": expense.ticket_id,
            "has_file": bool(expense.invoice_file_path and files.get_storage().exists(expense.invoice_file_path))})
    by_vendor: dict[tuple[str, str], int] = {}
    for row in expense_rows:
        key = (row["category"], row["vendor"])
        by_vendor[key] = by_vendor.get(key, 0) + row["amount_agorot"]
    collection = ledger.collection_status(db, building_id, period)
    debts = []
    for unit, overdue in ledger.overdue_by_unit(db, building_id):
        case = debt.open_case(db, unit.id)
        debts.append({"unit_id": unit.id, "unit_number": unit.number, "overdue_agorot": overdue,
                      "stage": case.stage.value if case else None})
    reconciliation = ledger.reconcile(db, building_id, end)
    invoice = db.scalar(select(CompanyInvoice).where(CompanyInvoice.building_id == building_id,
                                                     CompanyInvoice.period == period))
    return {
        "building_id": building.id, "building_name": building.name, "building_address": building.address,
        "building_city": building.city, "period": period, "start": start, "end": end,
        "bank_opening_agorot": bank_balance_at(db, building_id, start - timedelta(days=1)),
        "bank_closing_agorot": reconciliation.bank_balance_agorot,
        "ledger_balance_agorot": reconciliation.ledger_balance_agorot,
        "income_agorot": totals.income_agorot, "expenses_agorot": totals.expenses_agorot,
        "net_agorot": totals.net_agorot, "income_by_type": dict(totals.income_by_type),
        "expenses_by_category": dict(totals.expenses_by_category),
        "expenses_by_vendor": [{"category": c, "vendor": v, "amount_agorot": a} for (c, v), a in sorted(by_vendor.items())],
        "expenses": expense_rows,
        "payments_count": sum(1 for e in entries if e.kind == "income"),
        "collection": {"charged_agorot": collection.charged_agorot, "collected_agorot": collection.collected_agorot,
                       "rate_bp": collection.rate_bp, "rate_text": collection.rate_text,
                       "units_paid": collection.units_paid, "units_partial": collection.units_partial,
                       "units_open": collection.units_open},
        "total_debt_agorot": sum(d["overdue_agorot"] for d in debts), "debts": debts, "debt_as_of": local_today(),
        "tickets": sla.monthly_stats(db, building_id, period),
        "recurring": recurring_tasks.overview(db, building_id, period),
        "management_fee_paid_agorot": totals.expenses_by_category.get(common.MANAGEMENT_FEE_CATEGORY, 0),
        "management_invoice": ({"amount_agorot": invoice.amount_agorot, "vat_agorot": invoice.vat_agorot,
                                "paid_at": invoice.paid_at, "doc_id": invoice.provider_doc_id} if invoice else None),
    }


def totals_json(data: dict) -> dict:
    """What is kept on monthly_reports.totals_json (plain JSON, agorot)."""
    return {
        "bank_opening_agorot": data["bank_opening_agorot"], "bank_closing_agorot": data["bank_closing_agorot"],
        "income_agorot": data["income_agorot"], "expenses_agorot": data["expenses_agorot"],
        "net_agorot": data["net_agorot"], "income_by_type": data["income_by_type"],
        "expenses_by_category": data["expenses_by_category"], "collection_rate_bp": data["collection"]["rate_bp"],
        "charged_agorot": data["collection"]["charged_agorot"], "collected_agorot": data["collection"]["collected_agorot"],
        "total_debt_agorot": data["total_debt_agorot"], "units_in_debt": len(data["debts"]),
        "tickets_opened": data["tickets"]["opened"], "tickets_closed": data["tickets"]["closed"],
        "emergencies": len(data["tickets"]["emergencies"]),
        "management_fee_paid_agorot": data["management_fee_paid_agorot"],
    }


# ----------------------------------------------------------------------------
# HTML of the monthly report
# ----------------------------------------------------------------------------
def _table(headers: list[str], rows: list[list[str]], *, raw_last: bool = False) -> str:
    """Like common.html_table; with raw_last the last cell of each row is ready HTML (a link)."""
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = ""
    for row in rows:
        cells = [f"<td>{escape(str(c))}</td>" for c in (row[:-1] if raw_last else row)]
        if raw_last:
            cells.append(f"<td>{row[-1]}</td>")
        body += "<tr>" + "".join(cells) + "</tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _hours_text(hours: float | None) -> str:
    if hours is None:
        return "אין קריאות שנסגרו החודש"
    if hours < 48:
        return f"{hours:.0f} שעות"
    return f"{hours / 24:.1f} ימים"


def _figure(agorot: int) -> str:
    """An amount as a key figure: the number large, the shekel sign small."""
    return documents.figure_amount(ils(agorot))


def monthly_report_html(data: dict, audience: str) -> str:
    """audience: "committee" (debt per unit, confidential) or "residents" (debt as a total;
    nothing in it names a unit or a person)."""
    committee = audience == "committee"
    period_he = format_period(data["period"])
    parts = [f"<h1>דוח חודשי: {period_he}</h1>",
             f"<p>{escape(data['building_name'])}, {escape(data['building_address'])}, {escape(data['building_city'])}<br>"
             f"הדוח הופק ביום {format_date(local_today())}. "
             + ("גרסת הנציגות." if committee else "גרסה לבעלי הדירות.") + "</p>"]
    if committee:
        parts.append(f'<p><strong class="doc-tag">{CONFIDENTIAL}</strong></p>')
    collection = data["collection"]
    parts.append(documents.figures_html([
        ("יתרת הבנק בסוף החודש", _figure(data["bank_closing_agorot"]), format_date(data["end"])),
        ("הכנסות החודש", _figure(data["income_agorot"]), f"{data['payments_count']} תשלומים"),
        ("הוצאות החודש", _figure(data["expenses_agorot"]), f"{len(data['expenses'])} הוצאות"),
        ("אחוז הגבייה", escape(collection["rate_text"]), f"חיובי {period_he}")]))

    parts.append("<h2>חשבון הבנק של הבניין</h2>")
    parts.append(_table(["", "סכום (₪)"], [
        [f"יתרת פתיחה ({format_date(data['start'])})", ils(data["bank_opening_agorot"])],
        [f"יתרת סגירה ({format_date(data['end'])})", ils(data["bank_closing_agorot"])]]))

    parts.append("<h2>הכנסות לפי סוג</h2>")
    income_rows = [[INCOME_TYPE_HE.get(kind, kind), ils(amount)] for kind, amount in sorted(data["income_by_type"].items())]
    income_rows.append(["סך ההכנסות", ils(data["income_agorot"])])
    parts.append(_table(["סוג", "סכום (₪)"], income_rows))
    parts.append(f"<p>מספר התשלומים שהתקבלו בחודש: {data['payments_count']}. לכל תשלום הופקה קבלה ממוספרת.</p>")

    parts.append("<h2>הוצאות לפי קטגוריה וספק</h2>")
    vendor_rows = [[row["category"], row["vendor"] or "—", ils(row["amount_agorot"])] for row in data["expenses_by_vendor"]]
    vendor_rows.append(["סך ההוצאות", "", ils(data["expenses_agorot"])])
    parts.append(_table(["קטגוריה", "ספק", "סכום (₪)"], vendor_rows))

    parts.append("<h2>פירוט ההוצאות והחשבוניות</h2>")
    if data["expenses"]:
        rows = []
        for row in data["expenses"]:
            url = invoice_url(data["building_id"], row["expense_id"], audience)
            label = "הורדת החשבונית" if row["has_file"] else "הורדת האסמכתה"
            rows.append([format_date(row["date"]), row["category"], row["vendor"] or "—", row["invoice_number"] or "—",
                         ils(row["amount_agorot"]), f'<a href="{escape(url)}">{label}</a>'])
        parts.append(_table(["תאריך", "קטגוריה", "ספק", "מספר חשבונית", "סכום (₪)", "קובץ"], rows, raw_last=True))
        parts.append("<p>הקישורים נפתחים אחרי כניסה למערכת"
                     + (" של חבר נציגות." if committee else " של בעל דירה בבניין.") + "</p>")
    else:
        parts.append("<p>לא שולמו הוצאות בחודש הזה.</p>")
    parts.append(documents.bars_html([("הכנסות", data["income_agorot"], f"{ils(data['income_agorot'])} ₪"),
                                      ("הוצאות", data["expenses_agorot"], f"{ils(data['expenses_agorot'])} ₪")]))
    parts.append(f"<p><strong>עודף (גירעון) החודש: {ils(data['net_agorot'])} ₪</strong></p>")

    parts.append("<h2>גבייה</h2>")
    parts.append(f"<p>אחוז הגבייה של חיובי {period_he}: <strong>{collection['rate_text']}</strong> "
                 f"({ils(collection['collected_agorot'])} ₪ מתוך {ils(collection['charged_agorot'])} ₪).</p>")
    if collection["charged_agorot"] > 0:
        parts.append(documents.bars_html([("נגבה", collection["collected_agorot"], collection["rate_text"])],
                                         scale=collection["charged_agorot"], track=True))
    parts.append("<h2>חוב כולל</h2>")
    parts.append(f"<p>סך החובות שמועד תשלומם עבר, נכון ליום {format_date(data['debt_as_of'])}: "
                 f"<strong>{ils(data['total_debt_agorot'])} ₪</strong>.</p>")
    if committee:
        if data["debts"]:
            parts.append(_table(["דירה", "חוב בפיגור (₪)", "שלב הטיפול"], [
                [d["unit_number"], ils(d["overdue_agorot"]),
                 claim_file.STAGE_HE.get(d["stage"], "טרם נפתח טיפול") if d["stage"] else "טרם נפתח טיפול"]
                for d in data["debts"]]))
        else:
            parts.append("<p>אין דירות בפיגור.</p>")
    else:
        parts.append("<p>הפירוט מוצג לנציגות בלבד. כל בעל דירה רשאי לעיין בכרטסת של דירתו.</p>")

    stats = data["tickets"]
    parts.append("<h2>קריאות שירות</h2>")
    parts.append(f"<p>נפתחו החודש: {stats['opened']}. נסגרו החודש: {stats['closed']}. "
                 f"זמן טיפול ממוצע: {_hours_text(stats['avg_hours_to_close'])}.</p>")
    parts.append("<h2>אירועי חירום</h2>")
    if stats["emergencies"]:
        if committee:
            parts.append(_table(["קריאה", "תיאור", "נפתחה", "ניסיונות הזעקה", "דקות עד אישור כונן"], [
                [str(e["ticket_id"]), e["summary"], format_date(e["opened_at"]), str(e["attempts"]),
                 "—" if e["minutes_to_accept"] is None else str(e["minutes_to_accept"])] for e in stats["emergencies"]]))
        else:
            parts.append(f"<p>מספר אירועי החירום החודש: {len(stats['emergencies'])}.</p>")
    else:
        parts.append("<p>לא היו אירועי חירום החודש.</p>")

    tasks = data["recurring"]
    parts.append("<h2>משימות תקופתיות</h2>")
    if tasks["done"]:
        parts.append(_table(["בוצעו החודש", "תאריך"], [[t["title"], format_date(t["done_on"])] for t in tasks["done"]]))
    else:
        parts.append("<p>לא נרשמו משימות תקופתיות שהושלמו החודש.</p>")
    if tasks["upcoming"]:
        parts.append(_table(["מתקרבות", "מועד"], [
            [t["title"], format_date(t["next_due"]) + (" (באיחור)" if t["overdue"] else "")] for t in tasks["upcoming"]]))

    parts.append("<h2>דמי הניהול ששולמו לחברה</h2>")
    invoice = data["management_invoice"]
    line = f"<p>שולם לחברת הניהול החודש מחשבון הבניין: <strong>{ils(data['management_fee_paid_agorot'])} ₪</strong>."
    if invoice:
        line += (f" חשבונית דמי הניהול של {period_he}: {ils(invoice['amount_agorot'])} ₪, "
                 f"מזה מע\"מ {ils(invoice['vat_agorot'])} ₪"
                 + (f"; שולמה ביום {format_date(invoice['paid_at'])}." if invoice["paid_at"] else "; טרם שולמה."))
    parts.append(line + "</p>")
    return "".join(parts)


def monthly_report_pdf(data: dict, audience: str) -> bytes:
    return documents.html_to_pdf(monthly_report_html(data, audience), title=f"דוח חודשי {format_period(data['period'])}")


# ----------------------------------------------------------------------------
# Month close (plan 4.7 steps 1-4)
# ----------------------------------------------------------------------------
def close_gaps(db: Session, building_id: int, check: dict) -> list[dict]:
    """The gap list of a month that cannot be closed, in plain values for the screen and the message."""
    gaps: list[dict] = []
    for tx_id in check["unmatched_transaction_ids"]:
        tx = db.get(BankTransaction, tx_id)
        gaps.append({"kind": "unmatched_transaction", "transaction_id": tx.id, "date": tx.value_date.isoformat(),
                     "amount_agorot": tx.amount_agorot, "description": tx.description or "",
                     "text": f"תנועת בנק לא מזוהה מיום {format_date(tx.value_date)}: {ils(tx.amount_agorot)} ₪, "
                             f"{tx.description or 'בלי תיאור'}"})
    if not check["statement_complete"]:
        covered = check["statement_covered_through"]
        until = f"מגיע עד {format_date(covered)}" if covered else "עוד לא הועלה"
        gaps.append({"kind": "statement_incomplete", "covered_through": covered.isoformat() if covered else None,
                     "text": f"דף הבנק {until}; צריך דף שמכסה את כל החודש, עד {format_date(common.period_end(check['period']))}"})
    if check["difference_agorot"]:
        gaps.append({"kind": "difference", "amount_agorot": check["difference_agorot"],
                     "text": f"הפרש לא מוסבר בין הפנקס לבנק: {ils(check['difference_agorot'])} ₪"})
    if check["statement_gap_agorot"]:
        gaps.append({"kind": "statement_gap", "amount_agorot": check["statement_gap_agorot"],
                     "text": f"היתרה המחושבת שונה מהיתרה שבדף הבנק ב-{ils(check['statement_gap_agorot'])} ₪ (ייתכן שחסרות שורות)"})
    return gaps


def get_report(db: Session, building_id: int, period: str) -> MonthlyReport | None:
    return db.scalar(select(MonthlyReport).where(MonthlyReport.building_id == building_id, MonthlyReport.period == period))


def needs_owner_review(building: Building, period: str) -> bool:
    """Plan 4.7 step 3: in a building's first months the owner reads the report before it goes out."""
    months = get_settings().REPORT_REVIEW_MONTHS
    if months <= 0:
        return False
    if building.start_date is None:
        return True
    return period < common.shift_period(period_of(building.start_date), months)


def close_month(db: Session, building_id: int, period: str, *, notify_gaps: bool = True,
                send: bool = True) -> MonthlyReport:
    """Close one month of one building. Does not commit.

    Blocked: status `blocked`, totals_json = {"gaps": [...]}, and (once per building and
    month) the committee and the owner get the gap list. Calling again after the gaps are
    fixed produces the report. A report that was already sent is returned as it is."""
    common.check_period(period)
    building = common.get_building(db, building_id)
    report = get_report(db, building_id, period)
    if report is not None and report.status == ReportStatus.SENT:
        return report
    if report is None:
        report = MonthlyReport(building_id=building_id, period=period, status=ReportStatus.DRAFT)
        db.add(report)
        db.flush()
    check = ledger.month_close_check(db, building_id, period)
    if not check["ok"]:
        gaps = close_gaps(db, building_id, check)
        report.status = ReportStatus.BLOCKED
        report.totals_json = {"blocked": True, "gaps": gaps}
        report.committee_pdf_path = report.residents_pdf_path = None
        audit.record(db, action="month_close_blocked", entity="monthly_reports", entity_id=report.id,
                     building_id=building_id, after={"period": period, "gaps": len(gaps)})
        if notify_gaps and scheduler.claim_in_session(db, "month_close_gaps", f"month_close_gaps:{building_id}:{period}"):
            lines = "\n".join(f"- {gap['text']}" for gap in gaps[:15])
            more = f"\nועוד {len(gaps) - 15} פערים; הרשימה המלאה בלוח הבקרה." if len(gaps) > 15 else ""
            text = (f"שלום, אי אפשר עדיין לסגור את חודש {format_period(period)} של {building.name}. הפערים:\n{lines}{more}\n"
                    f"אחרי העלאת דף בנק מלא וזיהוי התנועות בלוח הבקרה, הדוח החודשי יופק.\n{notify.signature()}")
            notify.send_committee(db, building_id, T_COMMITTEE_BLOCKED, text,
                                  {"building_name": building.name, "period": format_period(period), "gaps": len(gaps),
                                   "brand_name": get_settings().BRAND_NAME},
                                  approvers_only=False)
            handoff.alert_owner(db, "month_close_blocked",
                                f"סגירת חודש {format_period(period)} של {building.name} חסומה: {len(gaps)} פערים",
                                building_id=building_id, detail={"period": period})
        db.flush()
        return report

    data = report_data(db, building_id, period)
    storage = files.get_storage()
    report.committee_pdf_path = storage.save(
        files.building_key(building_id, "reports", f"monthly-{period}-committee.pdf"), monthly_report_pdf(data, "committee"))
    report.residents_pdf_path = storage.save(
        files.building_key(building_id, "reports", f"monthly-{period}-residents.pdf"), monthly_report_pdf(data, "residents"))
    report.totals_json = totals_json(data)
    report.status = ReportStatus.DRAFT
    audit.record(db, action="month_closed", entity="monthly_reports", entity_id=report.id, building_id=building_id,
                 after={"period": period, "income_agorot": data["income_agorot"], "expenses_agorot": data["expenses_agorot"]})
    db.flush()
    if needs_owner_review(building, period):
        handoff.alert_owner(db, "monthly_report_review",
                            f"הדוח החודשי של {building.name} ל{format_period(period)} מוכן וממתין לבדיקה לפני שליחה",
                            building_id=building_id, detail={"period": period},
                            dedupe_key=f"report_review:{building_id}:{period}")
    elif send:
        send_report(db, report)
    return report


def approve_and_send(db: Session, report_id: int, by_person_id: int) -> MonthlyReport:
    """The owner read the draft (plan 4.7 step 3) and releases it."""
    report = db.get(MonthlyReport, report_id)
    if report is None or report.status not in (ReportStatus.DRAFT, ReportStatus.REVIEWED) or not report.committee_pdf_path:
        raise ValueError("אין דוח שממתין לבדיקה")
    report.status = ReportStatus.REVIEWED
    audit.record(db, action="monthly_report_reviewed", entity="monthly_reports", entity_id=report.id,
                 building_id=report.building_id, actor_name=f"person:{by_person_id}", after={"period": report.period})
    db.flush()
    return send_report(db, report)


def report_recipients(db: Session, building_id: int) -> tuple[list[Person], list[Person]]:
    """(committee members, apartment owners who are not on the committee). Tenants never
    get the building's reports (plan 2.3 finding 23)."""
    committee = common.committee_people(db, building_id)
    committee_ids = {p.id for p in committee}
    owners: dict[int, Person] = {}
    for unit in db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id)):
        for person in common.owners_of(db, unit.id):
            if person.id not in committee_ids:
                owners.setdefault(person.id, person)
    return committee, list(owners.values())


def send_report(db: Session, report: MonthlyReport) -> MonthlyReport:
    """Plan 4.7 step 4: the committee version to the committee members, the residents'
    version to every apartment owner. Sets status `sent`."""
    if not report.committee_pdf_path or not report.residents_pdf_path:
        raise ValueError("הדוח עוד לא הופק")
    building = common.get_building(db, report.building_id)
    period_he = format_period(report.period)
    committee, owners = report_recipients(db, report.building_id)
    base = get_settings().BASE_URL.rstrip("/")
    for person in committee:
        text = (f"שלום {person.full_name}, הדוח החודשי של {building.name} ל{period_he} מצורף (גרסת הנציגות, כולל פירוט חוב "
                f"לפי דירה). הדוח חסוי ואינו להפצה לכלל הדיירים.\nכל הדוחות: {base}/dashboard/{building.id}/reports\n"
                f"{notify.signature()}")
        if notify.send(db, person, T_COMMITTEE_REPORT, text,
                       {"recipient_name": person.full_name, "building_name": building.name, "period": period_he,
                        "brand_name": get_settings().BRAND_NAME}, building_id=building.id) is not None:
            notify.send_file(db, person, report.committee_pdf_path, f"דוח חודשי {period_he} (נציגות)", building_id=building.id)
    for person in owners:
        if not person.phone_e164:
            continue
        text = (f"שלום {person.full_name}, הדוח החודשי של {building.name} ל{period_he} מצורף.\n"
                f"הכרטסת של דירתך והדוחות הקודמים: {base}/owner\n{notify.signature()}")
        row = messaging.send_template(db, person.phone_e164, T_OWNERS_REPORT,
                                      {"recipient_name": person.full_name, "building_name": building.name,
                                       "period": period_he, "brand_name": get_settings().BRAND_NAME, "text": text},
                                      building_id=building.id)
        if row.status.value != "suppressed":        # "הסר": the report is not a mandatory message
            messaging.send_document(db, person.phone_e164, report.residents_pdf_path, f"דוח חודשי {period_he}",
                                    building_id=building.id)
    report.status = ReportStatus.SENT
    report.sent_at = utcnow()
    audit.record(db, action="monthly_report_sent", entity="monthly_reports", entity_id=report.id,
                 building_id=building.id, after={"period": report.period, "committee": len(committee), "owners": len(owners)})
    db.flush()
    return report


def retry_blocked(db: Session, building_id: int) -> list[MonthlyReport]:
    """After a bank statement was uploaded or a line identified: try again to close the
    months of this building that are blocked. Returns the reports that are no longer blocked."""
    done = []
    for report in db.scalars(select(MonthlyReport).where(MonthlyReport.building_id == building_id,
                                                         MonthlyReport.status == ReportStatus.BLOCKED)
                             .order_by(MonthlyReport.period)):
        if ledger.month_close_check(db, building_id, report.period)["ok"]:
            done.append(close_month(db, building_id, report.period, notify_gaps=False))
    return done


@scheduler.job("monthly_close_and_report")
def monthly_close_and_report(db: Session, now: datetime) -> None:
    """3rd of the month (plan 5.4): close the previous month of every building. In January
    and July also the six-monthly statement; in January the annual assembly pack."""
    today = to_local(now).date()
    period = common.shift_period(period_of(today), -1)
    errors = []
    for building_id in [b.id for b in common.billable_buildings(db)]:
        try:
            with audit.actor("job:monthly_close_and_report"):
                close_month(db, building_id, period)
                if today.month in (1, 7):
                    year, half = (today.year - 1, 2) if today.month == 1 else (today.year, 1)
                    save_half_year_report(db, building_id, year, half)
                if today.month == 1:
                    save_annual_pack(db, building_id, today.year - 1)
            db.commit()
        except Exception as exc:  # noqa: BLE001 - one building must not stop the others; reported below
            db.rollback()
            errors.append(f"building {building_id}: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("monthly_close_and_report: " + "; ".join(errors))


# ----------------------------------------------------------------------------
# Six-monthly statement (standard bylaws, section 16)
# ----------------------------------------------------------------------------
def half_bounds(year: int, half: int) -> tuple[date, date]:
    if half not in (1, 2):
        raise ValueError("half must be 1 or 2")
    return (date(year, 1, 1), date(year, 6, 30)) if half == 1 else (date(year, 7, 1), date(year, 12, 31))


def _span_html(db: Session, building: Building, start: date, end: date, *, with_ledger_by_month: bool = True) -> list[str]:
    """The financial body shared by the six-monthly statement and the annual report. It
    never names a unit or a person: it goes to every apartment owner."""
    totals = ledger.ledger_totals(db, building.id, start, end)
    entries = ledger.ledger_entries(db, building.id, start, end)
    parts: list[str] = [documents.figures_html([
        ("הכנסות בתקופה", _figure(totals.income_agorot), ""),
        ("הוצאות בתקופה", _figure(totals.expenses_agorot), ""),
        ("עודף (גירעון) לתקופה", _figure(totals.net_agorot), ""),
        ("יתרת הבנק בסוף התקופה", _figure(ledger.reconcile(db, building.id, end).bank_balance_agorot), format_date(end))])]

    parts.append(f"<h2>{SECTION_16_HEADINGS[1]}</h2>")
    rows = [[INCOME_TYPE_HE.get(kind, kind), ils(amount)] for kind, amount in sorted(totals.income_by_type.items())]
    rows.append(["סך ההכנסות", ils(totals.income_agorot)])
    parts.append(_table(["סוג", "סכום (₪)"], rows))
    numbers = sorted(db.scalars(
        select(Receipt.number).join(Payment, Payment.id == Receipt.payment_id)
        .where(Receipt.building_id == building.id, Payment.id.in_([e.payment_id for e in entries if e.payment_id] or [0]))))
    gaps = receipts.numbering_gaps(db, building.id)
    if numbers:
        parts.append(f"<p>לכל תשלום שהתקבל הופקה קבלה ממוספרת בשם הנציגות. בתקופה הופקו {len(numbers)} קבלות, "
                     f"ממספר {numbers[0]} עד מספר {numbers[-1]}. "
                     + ("המספור רציף, בלי חורים." if not gaps else f"במספור חסרים המספרים: {', '.join(map(str, gaps))}.") + "</p>")
    else:
        parts.append("<p>לא התקבלו תשלומים בתקופה.</p>")

    parts.append(f"<h2>{SECTION_16_HEADINGS[2]}</h2>")
    by_vendor: dict[tuple[str, str], list[int]] = {}
    without_file = 0
    for entry in entries:
        if entry.kind != "expense":
            continue
        expense = db.get(Expense, entry.expense_id)
        vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
        bucket = by_vendor.setdefault((expense.category, vendor.name if vendor else ""), [0, 0])
        bucket[0] += expense.amount_agorot
        bucket[1] += 1
        if not expense.invoice_file_path and expense.category not in (common.CLEARING_FEE_CATEGORY, common.BANK_FEE_CATEGORY):
            without_file += 1
    rows = [[c, v or "—", str(n), ils(a)] for (c, v), (a, n) in sorted(by_vendor.items())]
    rows.append(["סך ההוצאות", "", "", ils(totals.expenses_agorot)])
    parts.append(_table(["קטגוריה", "ספק", "מספר חשבוניות", "סכום (₪)"], rows))
    parts.append("<p>לכל הוצאה נשמרת חשבונית או קבלה על שם הנציגות; הוצאה בלי אסמכתה אינה נכנסת לרשימת התשלומים. "
                 + (f"ל-{without_file} הוצאות בתקופה נרשם מספר חשבונית בלי קובץ מצורף. " if without_file else "")
                 + "החשבוניות עצמן מקושרות בדוחות החודשיים ונגישות לעיון.</p>")
    parts.append(f"<p><strong>עודף (גירעון) לתקופה: {ils(totals.net_agorot)} ₪</strong></p>")

    parts.append(f"<h2>{SECTION_16_HEADINGS[3]}</h2>")
    if with_ledger_by_month:
        months: dict[str, list[int]] = {}
        for entry in entries:
            bucket = months.setdefault(period_of(entry.date), [0, 0])
            bucket[0 if entry.kind == "income" else 1] += entry.amount_agorot
        parts.append(documents.columns_html([(format_period(p), i, x) for p, (i, x) in sorted(months.items())],
                                            "הכנסות", "הוצאות"))
        parts.append(_table(["חודש", "הכנסות (₪)", "הוצאות (₪)", "עודף (גירעון) (₪)"], [
            [format_period(p), ils(i), ils(x), ils(i - x)] for p, (i, x) in sorted(months.items())]))
    parts.append(f"<p>הפנקס מנוהל באופן שוטף, על בסיס מזומן, וכולל {len(entries)} רישומים בתקופה. "
                 'הפנקס המלא, שורה אחר שורה, <span class="doc-keep">מובא לאישור האסיפה הכללית</span> '
                 "ועומד לעיון בעלי הדירות.</p>")

    rec_open = ledger.reconcile(db, building.id, start - timedelta(days=1))
    rec_close = ledger.reconcile(db, building.id, end)
    parts.append(f"<h2>{SECTION_16_HEADINGS[4]}</h2>")
    account = (f"{building.bank_name or '________'}, סניף {building.bank_branch or '____'}, "
               f"חשבון {building.bank_account or '________'}")
    parts.append(f"<p>כל ההכנסות מופקדות בחשבון הבנק שעל שם הבית המשותף: {escape(account)}. "
                 "חברת הניהול אינה מחזיקה בכספי הבניין ואין לה זכות חתימה בחשבון.</p>")
    parts.append(_table(["", "סכום (₪)"], [
        [f"יתרת הבנק בתחילת התקופה ({format_date(start)})", ils(rec_open.bank_balance_agorot)],
        [f"יתרת הבנק בסוף התקופה ({format_date(end)})", ils(rec_close.bank_balance_agorot)],
        ["יתרת הפנקס בסוף התקופה", ils(rec_close.ledger_balance_agorot)],
        ["תשלומי אשראי שטרם זוכו בבנק", ils(rec_close.in_transit_agorot)],
        ["תשלומים שדווחו וטרם נראו בבנק", ils(rec_close.undeposited_agorot)],
        ["הוצאות ששולמו וטרם נראו בבנק", ils(rec_close.expenses_not_in_bank_agorot)],
        ["תנועות בנק שטרם זוהו", ils(rec_close.unmatched_bank_agorot)],
        ["הפרש לא מוסבר", ils(rec_close.difference_agorot)]]))

    parts.append("<h2>חוב כולל</h2>")
    parts.append(f"<p>סך החובות שמועד תשלומם עבר, נכון ליום {format_date(local_today())}: "
                 f"<strong>{ils(ledger.total_debt(db, building.id))} ₪</strong>. "
                 "הפירוט מוצג לנציגות בלבד.</p>")
    return parts


def half_year_report_html(db: Session, building_id: int, year: int, half: int) -> str:
    building = common.get_building(db, building_id)
    start, end = half_bounds(year, half)
    parts = [f"<h1>{SECTION_16_HEADINGS[0]}</h1>",
             f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
             f"התקופה: {format_date(start)} עד {format_date(end)}. הופק ביום {format_date(local_today())}.<br>"
             "הדוח מוגש לפי סעיף 16(ב) לתקנון המצוי שבתוספת לחוק המקרקעין, התשכ\"ט-1969.</p>"]
    parts += _span_html(db, building, start, end)
    parts.append(f"<h2>{SECTION_16_HEADINGS[5]}</h2>")
    parts.append("<p>כל בעל דירה רשאי לעיין, בכל עת סבירה, בפנקס, בחשבונות, בקבלות ובדוחות של הבית המשותף, "
                 "וכן בכרטסת המלאה של דירתו: בגישת הצפייה המקוונת או בפנייה לנציגות. "
                 "פירוט חוב של דירה אחרת אינו נמסר אלא באישור הנציגות.</p>")
    parts.append(f"<h2>{SECTION_16_HEADINGS[6]}</h2>")
    parts.append(f"<p>שנת הכספים של הבית המשותף היא השנה הקלנדרית. הדוח הזה מכסה את החציון "
                 f"{'הראשון' if half == 1 else 'השני'} של שנת {year}.</p>")
    return "".join(parts)


def half_year_report_pdf(db: Session, building_id: int, year: int, half: int) -> bytes:
    return documents.html_to_pdf(half_year_report_html(db, building_id, year, half),
                                 title=f"דין וחשבון כספי חצי שנתי {year}/{half}")


def _save_generated(db: Session, building_id: int, title: str, filename: str, data: bytes, content_type: str) -> Document:
    """Store a generated report as a document of the building (doc_type other), once per title."""
    existing = db.scalar(select(Document).where(Document.building_id == building_id, Document.title == title))
    key = files.get_storage().save(files.building_key(building_id, "reports", filename), data)
    if existing is not None:
        existing.file_path, existing.size_bytes, existing.uploaded_at = key, len(data), utcnow()
        db.flush()
        return existing
    doc = Document(building_id=building_id, doc_type="other", title=title, file_path=key, original_filename=filename,
                   content_type=content_type, size_bytes=len(data), notes="generated")
    db.add(doc)
    db.flush()
    return doc


def save_half_year_report(db: Session, building_id: int, year: int, half: int) -> Document:
    name = f"דין וחשבון כספי חצי שנתי, {'ינואר עד יוני' if half == 1 else 'יולי עד דצמבר'} {year}"
    return _save_generated(db, building_id, name, f"half-year-{year}-H{half}.pdf",
                           half_year_report_pdf(db, building_id, year, half), "application/pdf")


# ----------------------------------------------------------------------------
# Annual assembly pack (January)
# ----------------------------------------------------------------------------
def annual_report_html(db: Session, building_id: int, year: int) -> str:
    building = common.get_building(db, building_id)
    start, end = date(year, 1, 1), date(year, 12, 31)
    parts = [f"<h1>דוח כספי שנתי לשנת {year}</h1>",
             f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
             f"הופק ביום {format_date(local_today())}, לקראת האסיפה הכללית השנתית.</p>"]
    parts += _span_html(db, building, start, end)
    return "".join(parts)


def budget_proposal_html(db: Session, building_id: int, year: int) -> str:
    """A proposal for next year: last year's paid expenses by category as the starting
    point, against the expected income from the monthly fees. The committee edits it."""
    from app.billing import charges

    building = common.get_building(db, building_id)
    start, end = date(year, 1, 1), date(year, 12, 31)
    totals = ledger.ledger_totals(db, building_id, start, end)
    months = len({period_of(e.date) for e in ledger.ledger_entries(db, building_id, start, end)}) or 1
    rows, proposed_total = [], 0
    for category, amount in sorted(totals.expenses_by_category.items()):
        yearly = common.div_half_up(amount * 12, months)
        proposed_total += yearly
        rows.append([category, ils(amount), ils(common.div_half_up(amount, months)), ils(yearly)])
    rows.append(["סך הכול", ils(totals.expenses_agorot), ils(common.div_half_up(totals.expenses_agorot, months)), ils(proposed_total)])
    income = charges.monthly_budget(db, building) * 12
    return "".join([
        f"<h1>הצעת תקציב לשנת {year + 1}</h1>",
        f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
        "הצעה לדיון ולאישור באסיפה הכללית. הנציגות רשאית לשנות כל שורה.</p>",
        f"<h2>הוצאות: בסיס שנת {year} ({months} חודשי פעילות)</h2>",
        _table(["קטגוריה", f"שולם ב-{year} (₪)", "ממוצע לחודש (₪)", f"הצעה ל-{year + 1} (₪)"], rows),
        "<h2>הכנסות צפויות</h2>",
        _table(["", "סכום (₪)"], [["התשלומים החודשיים של כל הדירות, 12 חודשים", ils(income)],
                                  ["ההוצאות המוצעות", ils(proposed_total)],
                                  ["עודף (גירעון) צפוי", ils(income - proposed_total)]]),
        "<p>אם צפוי גירעון, האסיפה רשאית להחליט על עדכון התשלום החודשי או על תשלום מיוחד.</p>"])


def assembly_invitation_html(db: Session, building_id: int, year: int) -> str:
    building = common.get_building(db, building_id)
    return "".join([
        "<h1>הזמנה לאסיפה כללית שנתית</h1>",
        f"<p>לכבוד בעלי הדירות בבית המשותף ב{escape(building.address)}, {escape(building.city)}</p>",
        "<p>נציגות הבית מזמינה אתכם לאסיפה הכללית השנתית של בעלי הדירות (סעיף 5 לתקנון המצוי).</p>",
        "<p>מועד האסיפה: ________ בשעה ________<br>מקום האסיפה: ________</p>",
        "<h2>סדר היום</h2>",
        f"<ol><li>הצגת הדוח הכספי לשנת {year} ואישור החשבונות.</li><li>דיון בהצעת התקציב לשנת {year + 1} ואישורה.</li>"
        "<li>בחירת נציגות.</li><li>קביעת דרכי הניהול של הבית לשנה הקרובה.</li><li>שונות.</li></ol>",
        "<p>בעל דירה שאינו יכול להגיע רשאי להצביע באמצעות בא כוח שמונה בכתב. "
        "הדוח הכספי והצעת התקציב מצורפים להזמנה.</p>",
        "<p>בברכה,<br>נציגות הבית המשותף</p>"])


def annual_pack(db: Session, building_id: int, year: int) -> bytes:
    """ZIP: annual report, budget proposal, invitation to the annual assembly."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"annual-report-{year}.pdf",
                         documents.html_to_pdf(annual_report_html(db, building_id, year), title=f"דוח כספי שנתי {year}"))
        archive.writestr(f"budget-proposal-{year + 1}.pdf",
                         documents.html_to_pdf(budget_proposal_html(db, building_id, year), title=f"הצעת תקציב {year + 1}"))
        archive.writestr("assembly-invitation.pdf",
                         documents.html_to_pdf(assembly_invitation_html(db, building_id, year), title="הזמנה לאסיפה כללית"))
    return buffer.getvalue()


def save_annual_pack(db: Session, building_id: int, year: int) -> Document:
    return _save_generated(db, building_id, f"חבילת אסיפה שנתית {year}", f"annual-pack-{year}.zip",
                           annual_pack(db, building_id, year), "application/zip")


# ----------------------------------------------------------------------------
# Full export (plan 4.8 step 4; management agreement 9.6)
# ----------------------------------------------------------------------------
EXPORT_ITEMS = [
    ("01-unit-statements/", "כרטסות כל הדירות (PDF ו-CSV)"),
    ("02-ledger/", "פנקס הכנסות והוצאות (CSV ו-PDF)"),
    ("03-invoices/", "כל החשבוניות והאסמכתאות להוצאות"),
    ("04-receipts/", "כל הקבלות"),
    ("05-open-tickets/", "קריאות פתוחות"),
    ("06-vendors/", "רשימת ספקים וחוזים"),
    ("07-debt-notices/", "היסטוריית התראות לחייבים"),
    ("08-closing-report/", "דוח סגירה"),
    ("09-documents/", "מסמכים ודוחות שנשמרו"),
]


@dataclass
class Export:
    zip_bytes: bytes
    filenames: list[str] = field(default_factory=list)


def _csv(headers: list[str], rows: list[list[object]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def closing_report_html(db: Session, building_id: int) -> str:
    building = common.get_building(db, building_id)
    today = local_today()
    rec = ledger.reconcile(db, building_id, today)
    totals = ledger.ledger_totals(db, building_id)
    open_expenses = list(db.scalars(select(Expense).where(Expense.building_id == building_id,
                                                          Expense.status != ExpenseStatus.PAID)))
    balances = ledger.unit_balances(db, building_id)
    parts = [
        "<h1>דוח סגירה וחבילת מסירה</h1>",
        f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
        f"הופק ביום {format_date(today)}.</p><p><strong>{CONFIDENTIAL}</strong></p>",
        "<h2>מצב כספי</h2>",
        _table(["", "סכום (₪)"], [
            ["סך ההכנסות מתחילת הרישום", ils(totals.income_agorot)], ["סך ההוצאות מתחילת הרישום", ils(totals.expenses_agorot)],
            ["יתרת הפנקס", ils(rec.ledger_balance_agorot)], ["יתרת הבנק המחושבת", ils(rec.bank_balance_agorot)],
            ["הפרש לא מוסבר", ils(rec.difference_agorot)],
            ["הוצאות שטרם שולמו", ils(sum(e.amount_agorot for e in open_expenses))],
            ["סך החובות בפיגור", ils(ledger.total_debt(db, building_id))]]),
        "<h2>יתרות הדירות</h2>",
        _table(["דירה", "יתרה (₪)", ""], [[u.number, ils(b), "חוב" if b > 0 else ("זכות" if b < 0 else "מאוזן")] for u, b in balances]),
        "<h2>מה כלול בחבילה</h2>",
        "<ul>" + "".join(f"<li>{escape(folder)} {escape(title)}</li>" for folder, title in EXPORT_ITEMS) + "</ul>",
        "<p>החיובים החודשיים הקבועים בכרטיס אשראי אינם עוברים למנהל הבא: אמצעי התשלום שמורים אצל חברת הסליקה בלבד.</p>",
    ]
    return "".join(parts)


def build_export(db: Session, building_id: int) -> Export:
    """The hand-over package: every item of plan 4.8 step 4, in open formats (CSV, PDF)."""
    building = common.get_building(db, building_id)
    storage = files.get_storage()
    buffer = io.BytesIO()
    names: list[str] = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        def add(name: str, data: bytes) -> None:
            archive.writestr(name, data)
            names.append(name)

        units = list(db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id)))
        for unit in units:
            stem = f"01-unit-statements/unit-{files.safe_filename(unit.number)}"
            add(f"{stem}.pdf", ledger.unit_statement_pdf(db, unit.id))
            add(f"{stem}.csv", ledger.unit_statement_csv(db, unit.id))

        add("02-ledger/ledger.csv", ledger.ledger_csv(db, building_id))
        add("02-ledger/ledger.pdf", ledger.ledger_pdf(db, building_id))

        index = []
        for expense in db.scalars(select(Expense).where(Expense.building_id == building_id).order_by(Expense.id)):
            data, filename = expense_voucher(db, expense)
            vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
            add(f"03-invoices/{filename}", data)
            index.append([expense.id, expense.category, vendor.name if vendor else "", ils(expense.amount_agorot),
                          expense.invoice_number or "", expense.invoice_date.isoformat() if expense.invoice_date else "",
                          expense.status.value, filename])
        add("03-invoices/index.csv", _csv(["מספר הוצאה", "קטגוריה", "ספק", "סכום (₪)", "מספר חשבונית", "תאריך", "סטטוס", "קובץ"], index))

        index = []
        for receipt in db.scalars(select(Receipt).where(Receipt.building_id == building_id).order_by(Receipt.number)):
            key = receipts.ensure_pdf(db, receipt)
            payment = db.get(Payment, receipt.payment_id)
            unit = db.get(Unit, payment.unit_id) if payment.unit_id else None
            filename = f"receipt-{receipt.number:06d}.pdf"
            add(f"04-receipts/{filename}", storage.read(key))
            index.append([receipt.number, to_local(payment.received_at).date().isoformat(), unit.number if unit else "",
                          ils(payment.amount_agorot), common.METHOD_HE.get(payment.method.value, payment.method.value), filename])
        add("04-receipts/index.csv", _csv(["מספר קבלה", "תאריך", "דירה", "סכום (₪)", "אמצעי תשלום", "קובץ"], index))

        rows = []
        for ticket in tickets.open_tickets(db, building_id):
            vendor = db.get(Vendor, ticket.assigned_vendor_id) if ticket.assigned_vendor_id else None
            rows.append([ticket.id, ticket.category, ticket.urgency.value, ticket.status.value, ticket.location or "",
                         ticket.description or "", to_local(ticket.opened_at).date().isoformat(), vendor.name if vendor else ""])
        add("05-open-tickets/open-tickets.csv",
            _csv(["מספר קריאה", "קטגוריה", "דחיפות", "סטטוס", "מיקום", "תיאור", "נפתחה", "ספק"], rows))

        rows = []
        for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id).order_by(BuildingVendor.id)):
            vendor = link.vendor
            contract_file = ""
            if link.contract_file_path and storage.exists(link.contract_file_path):
                contract_file = f"contract-{vendor.id}-{files.safe_filename(link.contract_file_path.rsplit('/', 1)[-1])}"
                add(f"06-vendors/{contract_file}", storage.read(link.contract_file_path))
            rows.append([vendor.name, link.trade.value, vendor.phone_e164 or "", vendor.license_number or "",
                         vendor.license_expiry.isoformat() if vendor.license_expiry else "",
                         vendor.insurance_expiry.isoformat() if vendor.insurance_expiry else "",
                         "כן" if link.is_on_call else "לא", ils(link.contract_monthly_agorot) if link.contract_monthly_agorot else "",
                         link.contract_end_date.isoformat() if link.contract_end_date else "", contract_file])
        add("06-vendors/vendors.csv", _csv(["ספק", "מקצוע", "טלפון", "מספר רישיון", "תוקף רישיון", "תוקף ביטוח", "כונן",
                                             "חוזה חודשי (₪)", "סיום החוזה", "קובץ החוזה"], rows))

        rows = []
        cases = list(db.scalars(select(DebtCase).where(DebtCase.building_id == building_id).order_by(DebtCase.id)))
        for case in cases:
            unit = db.get(Unit, case.unit_id)
            for action in db.scalars(select(DebtAction).where(DebtAction.debt_case_id == case.id).order_by(DebtAction.at, DebtAction.id)):
                filename = ""
                if action.document_file_path and storage.exists(action.document_file_path):
                    filename = f"case-{case.id}-action-{action.id}-{files.safe_filename(action.document_file_path.rsplit('/', 1)[-1])}"
                    add(f"07-debt-notices/{filename}", storage.read(action.document_file_path))
                rows.append([case.id, unit.number, claim_file.STAGE_HE.get(action.stage.value, action.stage.value),
                             to_local(action.at).date().isoformat(), action.delivery_proof or "",
                             action.approved_by_person_id or "", filename])
        add("07-debt-notices/debt-actions.csv",
            _csv(["תיק", "דירה", "שלב", "תאריך", "אישור מסירה", "אושר בידי (מזהה אדם)", "קובץ"], rows))

        add("08-closing-report/closing-report.pdf",
            documents.html_to_pdf(closing_report_html(db, building_id), title="דוח סגירה"))

        for report in db.scalars(select(MonthlyReport).where(MonthlyReport.building_id == building_id).order_by(MonthlyReport.period)):
            for kind, key in (("committee", report.committee_pdf_path), ("residents", report.residents_pdf_path)):
                if key and storage.exists(key):
                    add(f"09-documents/monthly-report-{report.period}-{kind}.pdf", storage.read(key))
        for doc in db.scalars(select(Document).where(Document.building_id == building_id).order_by(Document.id)):
            if storage.exists(doc.file_path):
                add(f"09-documents/document-{doc.id}-{files.safe_filename(doc.original_filename or 'file')}", storage.read(doc.file_path))

        readme = [f"חבילת מסירה: {building.name}, {building.address}, {building.city}", f"הופקה ביום {format_date(local_today())}", ""]
        readme += [f"{folder}  {title}" for folder, title in EXPORT_ITEMS]
        add("README.txt", "\n".join(readme).encode("utf-8"))
    audit.record(db, action="full_export_built", entity="buildings", entity_id=building_id, building_id=building_id,
                 after={"files": len(names)})
    return Export(zip_bytes=buffer.getvalue(), filenames=names)
