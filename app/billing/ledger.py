"""The books: income-and-expense ledger, unit statements, balances, collection status
and the bank reconciliation (section 16 of the standard bylaws; plan 2.3, 4.7).

Cash basis, as a house committee keeps its books:
- income  = every payment, on the day it was received, at its gross amount;
- expense = every expense marked paid, on the day it was paid. The clearing company's
  fees are expenses (category "עמלות סליקה"), so a unit's balance is cleared by the
  gross amount while the bank receives the net.

The accounting identity that reconcile() checks:

    opening bank balance + income - expenses  =  ledger balance
    ledger balance - (items that are in the books but not yet in the bank)
                   + (items that are in the bank but not yet in the books)  =  bank balance

where the open items are: card/Bit payments the clearing company has not paid out yet
(net of fees), reported cash/cheques not yet seen in the bank, paid expenses not yet
seen in the bank, and bank lines nobody has identified. `difference_agorot` is what is
left unexplained and must be 0. When there are no open items at all the ledger balance
equals the bank balance exactly.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, payments
from app.billing.common import ils
from app.core import documents
from app.core.models import (
    AuditLog,
    BankMatchStatus,
    BankTransaction,
    Building,
    Charge,
    ChargeStatus,
    ChargeType,
    Expense,
    ExpenseStatus,
    Payment,
    PaymentAllocation,
    PaymentMethod,
    PaymentSource,
    Receipt,
    Unit,
    Vendor,
)
from app.core.timeutil import format_date, format_period, local_today, to_local


# ----------------------------------------------------------------------------
# Income and expense ledger
# ----------------------------------------------------------------------------
@dataclass
class LedgerEntry:
    date: date
    kind: str                    # "income" | "expense"
    description: str
    reference: str               # receipt number / invoice number
    category: str
    amount_agorot: int           # positive; a reversed payment is a negative income line
    unit_number: str | None = None
    payment_id: int | None = None
    expense_id: int | None = None


def _in_range(d: date, start: date | None, end: date | None) -> bool:
    return (start is None or d >= start) and (end is None or d <= end)


def ledger_entries(db: Session, building_id: int, start: date | None = None, end: date | None = None) -> list[LedgerEntry]:
    """Every income and expense line of the building between two dates (inclusive), by date."""
    entries: list[LedgerEntry] = []
    units = {u.id: u.number for u in db.scalars(select(Unit).where(Unit.building_id == building_id))}
    rows = db.execute(select(Payment, Receipt.number).outerjoin(Receipt, Receipt.id == Payment.receipt_id)
                      .where(Payment.building_id == building_id).order_by(Payment.received_at, Payment.id)).all()
    for payment, receipt_number in rows:
        day = to_local(payment.received_at).date()
        if not _in_range(day, start, end):
            continue
        unit_number = units.get(payment.unit_id)
        method = common.METHOD_HE.get(payment.method.value, payment.method.value)
        if payment.amount_agorot < 0:
            description = f"ביטול תשלום, דירה {unit_number} ({method})"
        else:
            description = f"תשלום מדירה {unit_number} ({method})"
        entries.append(LedgerEntry(date=day, kind="income", description=description,
                                   reference=f"קבלה {receipt_number}" if receipt_number else "",
                                   category="תשלומי דיירים", amount_agorot=payment.amount_agorot,
                                   unit_number=unit_number, payment_id=payment.id))
    for expense in db.scalars(select(Expense).where(
            Expense.building_id == building_id, Expense.status == ExpenseStatus.PAID).order_by(Expense.paid_at, Expense.id)):
        day = to_local(expense.paid_at).date() if expense.paid_at else (expense.invoice_date or local_today())
        if not _in_range(day, start, end):
            continue
        vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
        entries.append(LedgerEntry(date=day, kind="expense", description=vendor.name if vendor else expense.category,
                                   reference=expense.invoice_number or "", category=expense.category,
                                   amount_agorot=expense.amount_agorot, expense_id=expense.id))
    entries.sort(key=lambda e: (e.date, e.kind != "income", e.payment_id or e.expense_id or 0))
    return entries


@dataclass
class LedgerTotals:
    income_agorot: int = 0
    expenses_agorot: int = 0
    income_by_type: dict[str, int] = field(default_factory=dict)        # charge type / "credit" -> agorot
    expenses_by_category: dict[str, int] = field(default_factory=dict)

    @property
    def net_agorot(self) -> int:
        return self.income_agorot - self.expenses_agorot


def ledger_totals(db: Session, building_id: int, start: date | None = None, end: date | None = None) -> LedgerTotals:
    totals = LedgerTotals()
    payment_ids = []
    for entry in ledger_entries(db, building_id, start, end):
        if entry.kind == "income":
            totals.income_agorot += entry.amount_agorot
            payment_ids.append(entry.payment_id)
        else:
            totals.expenses_agorot += entry.amount_agorot
            totals.expenses_by_category[entry.category] = totals.expenses_by_category.get(entry.category, 0) + entry.amount_agorot
    if payment_ids:
        rows = db.execute(
            select(Charge.type, func.sum(PaymentAllocation.amount_agorot))
            .select_from(PaymentAllocation).outerjoin(Charge, Charge.id == PaymentAllocation.charge_id)
            .where(PaymentAllocation.payment_id.in_(payment_ids)).group_by(Charge.type)).all()
        for charge_type, amount in rows:
            key = ChargeType(charge_type).value if charge_type is not None else "credit"
            totals.income_by_type[key] = totals.income_by_type.get(key, 0) + int(amount or 0)
    return totals


# ----------------------------------------------------------------------------
# Unit statement (כרטסת דירה)
# ----------------------------------------------------------------------------
@dataclass
class StatementLine:
    date: date
    kind: str                    # "charge" | "payment" | "reversal"
    description: str
    reference: str
    debit_agorot: int            # charge
    credit_agorot: int           # payment (negative for a reversal)
    balance_agorot: int          # running balance: positive = owes


@dataclass
class UnitStatement:
    unit_id: int
    unit_number: str
    lines: list[StatementLine]
    charged_agorot: int
    paid_agorot: int

    @property
    def balance_agorot(self) -> int:
        return self.charged_agorot - self.paid_agorot


def unit_statement(db: Session, unit_id: int) -> UnitStatement:
    """Every charge and payment of a unit since records began, with a running balance."""
    unit = common.get_unit(db, unit_id)
    raw: list[tuple[date, int, int, str, str, str, int, int]] = []
    for charge in db.scalars(select(Charge).where(Charge.unit_id == unit_id, Charge.status != ChargeStatus.CANCELLED)):
        day = charge.due_date or common.period_start(charge.period)
        description = charge.description or common.CHARGE_TYPE_HE.get(charge.type.value, charge.type.value)
        period = format_period(charge.period) if common.PERIOD_RE.match(charge.period or "") else (charge.period or "")
        raw.append((day, 0, charge.id, "charge", description, period, charge.amount_agorot, 0))
    rows = db.execute(select(Payment, Receipt.number).outerjoin(Receipt, Receipt.id == Payment.receipt_id)
                      .where(Payment.unit_id == unit_id)).all()
    for payment, receipt_number in rows:
        method = common.METHOD_HE.get(payment.method.value, payment.method.value)
        if payment.amount_agorot < 0:
            raw.append((to_local(payment.received_at).date(), 1, payment.id, "reversal", f"ביטול תשלום ({method})", "",
                        0, payment.amount_agorot))
        else:
            raw.append((to_local(payment.received_at).date(), 1, payment.id, "payment", f"תשלום ({method})",
                        f"קבלה {receipt_number}" if receipt_number else "", 0, payment.amount_agorot))
    raw.sort(key=lambda r: (r[0], r[1], r[2]))
    lines, balance, charged, paid = [], 0, 0, 0
    for day, _order, _id, kind, description, reference, debit, credit in raw:
        balance += debit - credit
        charged += debit
        paid += credit
        lines.append(StatementLine(date=day, kind=kind, description=description, reference=reference,
                                   debit_agorot=debit, credit_agorot=credit, balance_agorot=balance))
    return UnitStatement(unit_id=unit.id, unit_number=unit.number, lines=lines, charged_agorot=charged, paid_agorot=paid)


STATEMENT_HEADERS = ["תאריך", "פירוט", "אסמכתה", "חיוב (₪)", "תשלום (₪)", "יתרה (₪)"]


def _statement_rows(statement: UnitStatement) -> list[list[str]]:
    return [[format_date(line.date), line.description, line.reference,
             ils(line.debit_agorot) if line.debit_agorot else "", ils(line.credit_agorot) if line.credit_agorot else "",
             ils(line.balance_agorot)] for line in statement.lines]


def _csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")          # BOM: Excel opens Hebrew correctly


def unit_statement_csv(db: Session, unit_id: int) -> bytes:
    return _csv_bytes(STATEMENT_HEADERS, _statement_rows(unit_statement(db, unit_id)))


def unit_statement_html(db: Session, unit_id: int) -> str:
    statement = unit_statement(db, unit_id)
    unit = db.get(Unit, unit_id)
    building = db.get(Building, unit.building_id)
    return (f"<h1>כרטסת דירה {escape(unit.number)}</h1>"
            f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
            f"הופק ביום {format_date(local_today())}</p>"
            + documents.figures_html([("סך החיובים", documents.figure_amount(ils(statement.charged_agorot)), ""),
                                      ("סך התשלומים", documents.figure_amount(ils(statement.paid_agorot)), ""),
                                      ("יתרה", documents.figure_amount(ils(statement.balance_agorot)),
                                       "יתרה חיובית: חוב; יתרה שלילית: זכות")])
            + common.html_table(STATEMENT_HEADERS, _statement_rows(statement))
            + f"<p>סך החיובים: {ils(statement.charged_agorot)} ₪ · סך התשלומים: {ils(statement.paid_agorot)} ₪<br>"
              f"<strong>יתרה: {ils(statement.balance_agorot)} ₪</strong> (יתרה חיובית: חוב; יתרה שלילית: זכות)</p>")


def unit_statement_pdf(db: Session, unit_id: int) -> bytes:
    unit = db.get(Unit, unit_id)
    return documents.html_to_pdf(unit_statement_html(db, unit_id), title=f"כרטסת דירה {unit.number if unit else ''}")


LEDGER_HEADERS = ["תאריך", "סוג", "פירוט", "קטגוריה", "אסמכתה", "הכנסה (₪)", "הוצאה (₪)"]


def _ledger_rows(entries: list[LedgerEntry]) -> list[list[str]]:
    return [[format_date(e.date), "הכנסה" if e.kind == "income" else "הוצאה", e.description, e.category, e.reference,
             ils(e.amount_agorot) if e.kind == "income" else "", ils(e.amount_agorot) if e.kind == "expense" else ""]
            for e in entries]


def ledger_csv(db: Session, building_id: int, start: date | None = None, end: date | None = None) -> bytes:
    return _csv_bytes(LEDGER_HEADERS, _ledger_rows(ledger_entries(db, building_id, start, end)))


def ledger_pdf(db: Session, building_id: int, start: date | None = None, end: date | None = None) -> bytes:
    building = common.get_building(db, building_id)
    totals = ledger_totals(db, building_id, start, end)
    span = f"{format_date(start) if start else 'תחילת הרישום'} עד {format_date(end) if end else format_date(local_today())}"
    categories = common.html_table(["קטגוריה", "סכום (₪)"],
                                   [[name, ils(amount)] for name, amount in sorted(totals.expenses_by_category.items())])
    body = (f"<h1>פנקס הכנסות והוצאות</h1><p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)}<br>"
            f"תקופה: {span}</p>"
            + common.html_table(LEDGER_HEADERS, _ledger_rows(ledger_entries(db, building_id, start, end)))
            + f"<p>סך ההכנסות: {ils(totals.income_agorot)} ₪<br>סך ההוצאות: {ils(totals.expenses_agorot)} ₪<br>"
              f"<strong>עודף (גירעון) לתקופה: {ils(totals.net_agorot)} ₪</strong></p><h2>הוצאות לפי קטגוריה</h2>" + categories)
    return documents.html_to_pdf(body, title="פנקס הכנסות והוצאות")


# ----------------------------------------------------------------------------
# Balances and collection status
# ----------------------------------------------------------------------------
def unit_balances(db: Session, building_id: int) -> list[tuple[Unit, int]]:
    """(unit, balance) for every unit; positive = owes. For the committee only (plan 2.6)."""
    return [(unit, payments.unit_balance(db, unit.id))
            for unit in db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id))]


def overdue_by_unit(db: Session, building_id: int, as_of: date | None = None) -> list[tuple[Unit, int]]:
    """(unit, overdue debt) for the units that owe money whose due date has passed.
    A charge that is not due yet (next month's, created on the 25th) is not a debt."""
    from app.billing import debt

    as_of = as_of or local_today()
    out = []
    for unit in db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id)):
        overdue = debt.overdue_total(db, unit.id, as_of)
        if overdue > 0:
            out.append((unit, overdue))
    return out


def total_debt(db: Session, building_id: int, as_of: date | None = None) -> int:
    """Sum of the units' overdue debts (credits of other units are not netted against it)."""
    return sum(overdue for _unit, overdue in overdue_by_unit(db, building_id, as_of))


@dataclass
class CollectionStatus:
    period: str
    charged_agorot: int = 0
    collected_agorot: int = 0
    units_paid: int = 0
    units_partial: int = 0
    units_open: int = 0
    total_debt_agorot: int = 0          # overdue, all periods
    units_in_debt: int = 0

    @property
    def open_agorot(self) -> int:
        return self.charged_agorot - self.collected_agorot

    @property
    def rate_bp(self) -> int:
        """Collection rate in basis points (9350 = 93.50%)."""
        return self.collected_agorot * 10_000 // self.charged_agorot if self.charged_agorot > 0 else 0

    @property
    def rate_text(self) -> str:
        return f"{self.rate_bp // 100}.{self.rate_bp % 100:02d}%"


def collection_status(db: Session, building_id: int, period: str) -> CollectionStatus:
    """How much of one period's charges was collected (plan 4.2 step 7)."""
    common.check_period(period)
    status = CollectionStatus(period=period)
    per_unit: dict[int, list[int]] = {}
    for charge in db.scalars(select(Charge).where(Charge.building_id == building_id, Charge.period == period,
                                                  Charge.status != ChargeStatus.CANCELLED)):
        paid = min(payments.charge_paid(db, charge.id), charge.amount_agorot)
        status.charged_agorot += charge.amount_agorot
        status.collected_agorot += paid
        entry = per_unit.setdefault(charge.unit_id, [0, 0])
        entry[0] += charge.amount_agorot
        entry[1] += paid
    for charged, paid in per_unit.values():
        if paid >= charged:
            status.units_paid += 1
        elif paid > 0:
            status.units_partial += 1
        else:
            status.units_open += 1
    for _unit, overdue in overdue_by_unit(db, building_id):
        status.total_debt_agorot += overdue
        status.units_in_debt += 1
    return status


# ----------------------------------------------------------------------------
# Bank reconciliation
# ----------------------------------------------------------------------------
def bank_opening_balance(db: Session, building_id: int) -> int:
    """Balance of the bank account before the first bank line we hold: the value kept on
    the building, else derived from the first line's running balance, else 0."""
    building = common.get_building(db, building_id)
    if building.opening_bank_balance_agorot is not None:
        return building.opening_bank_balance_agorot
    first = db.scalars(select(BankTransaction).where(BankTransaction.building_id == building_id)
                       .order_by(BankTransaction.value_date, BankTransaction.id)).first()
    if first is not None and first.balance_after_agorot is not None:
        return first.balance_after_agorot - first.amount_agorot
    return 0


@dataclass
class Reconciliation:
    as_of: date
    opening_agorot: int = 0
    income_agorot: int = 0
    expenses_agorot: int = 0
    bank_movements_agorot: int = 0
    statement_balance_agorot: int | None = None      # the bank's own running balance on its last line
    in_transit_agorot: int = 0                       # card/Bit payments not paid out yet, net of fees
    undeposited_agorot: int = 0                      # reported cash/cheques/transfers not seen in the bank
    expenses_not_in_bank_agorot: int = 0             # paid expenses not seen in the bank
    unmatched_bank_agorot: int = 0                   # bank lines not identified (or ignored)
    unmatched_bank_lines: int = 0

    @property
    def ledger_balance_agorot(self) -> int:
        """opening + income - expenses."""
        return self.opening_agorot + self.income_agorot - self.expenses_agorot

    @property
    def bank_balance_agorot(self) -> int:
        """opening + all bank lines: the computed bank balance."""
        return self.opening_agorot + self.bank_movements_agorot

    @property
    def explained_agorot(self) -> int:
        return (self.in_transit_agorot + self.undeposited_agorot
                - self.expenses_not_in_bank_agorot - self.unmatched_bank_agorot)

    @property
    def difference_agorot(self) -> int:
        """Unexplained gap between the books and the bank. Must be 0."""
        return self.ledger_balance_agorot - self.bank_balance_agorot - self.explained_agorot

    @property
    def statement_gap_agorot(self) -> int | None:
        """Computed bank balance minus the bank's own balance (0 unless lines are missing)."""
        if self.statement_balance_agorot is None:
            return None
        return self.bank_balance_agorot - self.statement_balance_agorot

    @property
    def balanced(self) -> bool:
        return self.difference_agorot == 0 and self.statement_gap_agorot in (None, 0)

    @property
    def fully_reconciled(self) -> bool:
        """Balanced with no open items: the ledger balance equals the bank balance."""
        return (self.balanced and self.explained_agorot == 0 and self.in_transit_agorot == 0
                and self.undeposited_agorot == 0 and self.expenses_not_in_bank_agorot == 0
                and self.unmatched_bank_agorot == 0)


def reconcile(db: Session, building_id: int, as_of: date | None = None) -> Reconciliation:
    """Compare the books with the bank account as of a date (default: today)."""
    as_of = as_of or local_today()
    rec = Reconciliation(as_of=as_of, opening_agorot=bank_opening_balance(db, building_id))

    transactions = [t for t in db.scalars(select(BankTransaction).where(
        BankTransaction.building_id == building_id).order_by(BankTransaction.value_date, BankTransaction.id))
        if t.value_date <= as_of]
    tx_by_id = {t.id: t for t in transactions}
    payment_tx = {t.matched_payment_id: t for t in transactions if t.matched_payment_id is not None}
    expense_tx = {t.matched_expense_id: t for t in transactions if t.matched_expense_id is not None}
    rec.bank_movements_agorot = sum(t.amount_agorot for t in transactions)
    if transactions and transactions[-1].balance_after_agorot is not None:
        rec.statement_balance_agorot = transactions[-1].balance_after_agorot

    booked_payments: set[int] = set()
    for payment in db.scalars(select(Payment).where(Payment.building_id == building_id)):
        if to_local(payment.received_at).date() > as_of:
            continue
        booked_payments.add(payment.id)
        rec.income_agorot += payment.amount_agorot
        if payment.id in payment_tx or payment.settled_bank_transaction_id in tx_by_id:
            continue                                                    # already in the bank
        if payment.source == PaymentSource.WEBHOOK and payment.method in (PaymentMethod.CARD, PaymentMethod.BIT):
            rec.in_transit_agorot += payment.amount_agorot - (payment.fee_agorot or 0)
        else:
            rec.undeposited_agorot += payment.amount_agorot

    booked_expenses: set[int] = set()
    for expense in db.scalars(select(Expense).where(Expense.building_id == building_id,
                                                    Expense.status == ExpenseStatus.PAID)):
        day = to_local(expense.paid_at).date() if expense.paid_at else (expense.invoice_date or as_of)
        if day > as_of:
            continue
        booked_expenses.add(expense.id)
        rec.expenses_agorot += expense.amount_agorot
        if expense.id in expense_tx:
            continue                                                    # already in the bank
        if expense.category == common.CLEARING_FEE_CATEGORY:
            continue                    # never reaches the bank: the clearing company pays out net
        rec.expenses_not_in_bank_agorot += expense.amount_agorot

    for tx in transactions:
        identified = tx.match_status in (BankMatchStatus.AUTO, BankMatchStatus.MANUAL)
        if tx.matched_payment_id is not None and tx.matched_payment_id not in booked_payments:
            identified = False          # the payment is dated after as_of
        if tx.matched_expense_id is not None and tx.matched_expense_id not in booked_expenses:
            identified = False
        if not identified:
            rec.unmatched_bank_agorot += tx.amount_agorot
            rec.unmatched_bank_lines += 1
    return rec


def statement_covered_through(db: Session, building_id: int) -> date | None:
    """The last day the imported bank statements are known to cover: the date of the
    last bank line, or the day before the last upload (an upload shows everything up to
    then, even when the last days had no movement)."""
    last_line = db.scalar(select(func.max(BankTransaction.value_date)).where(BankTransaction.building_id == building_id))
    last_import = db.scalar(select(func.max(AuditLog.at)).where(
        AuditLog.building_id == building_id, AuditLog.action == "bank_statement_imported"))
    candidates = [d for d in (last_line, to_local(last_import).date() - timedelta(days=1) if last_import else None) if d]
    return max(candidates) if candidates else None


def month_close_check(db: Session, building_id: int, period: str, statement_through: date | None = None) -> dict:
    """Can the month be closed (plan 4.7 step 1)? Every bank line of the month must be
    matched, the statement must reach the end of the month, and the books must balance.
    `statement_through` overrides the derived coverage date."""
    start, end = common.period_start(period), common.period_end(period)
    unmatched = [t.id for t in db.scalars(select(BankTransaction).where(
        BankTransaction.building_id == building_id, BankTransaction.value_date >= start,
        BankTransaction.value_date <= end, BankTransaction.match_status == BankMatchStatus.UNMATCHED))]
    covered = statement_through or statement_covered_through(db, building_id)
    rec = reconcile(db, building_id, end)
    statement_complete = covered is not None and covered >= end
    return {"period": period, "ok": not unmatched and statement_complete and rec.balanced,
            "unmatched_transaction_ids": unmatched, "statement_complete": statement_complete,
            "statement_covered_through": covered, "difference_agorot": rec.difference_agorot,
            "statement_gap_agorot": rec.statement_gap_agorot}
