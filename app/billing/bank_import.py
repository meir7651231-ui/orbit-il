"""Bank statement import and automatic matching (plan 4.2 step 5, obstacle 3).

A committee member (or the owner) uploads the statement of the building's account as
CSV or Excel. Banks export different layouts, so columns are found by their header
names (auto-detection, or an explicit mapping), amounts may come as one signed column
or as separate credit/debit columns, and dates in several formats.

Importing the same lines again (the same file, or statements that overlap) adds nothing.

Matching rules (deterministic; a line is matched only when the evidence points to one
target, otherwise it stays `unmatched` for the manual queue):
- a pay-out of the clearing company  -> the card/Bit payments it contains (net of fees);
- an incoming transfer               -> a unit, by the unit number and/or the payer's
                                        name in the description, helped by the amount;
                                        a payment is then recorded (with a receipt);
- an outgoing transfer               -> an approved or paid expense of the same amount;
- a bank fee                         -> booked as an expense "עמלות בנק".
No line is ever matched twice, and no payment or expense is matched to two lines.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common, expenses, payments
from app.billing.common import BillingError
from app.core import audit
from app.core.models import (
    BankMatchStatus,
    BankTransaction,
    Expense,
    ExpenseStatus,
    Payment,
    PaymentMethod,
    PaymentSource,
    Person,
    Unit,
    UnitPerson,
    Vendor,
)
from app.core.timeutil import local_to_utc, local_today, to_local

# ----------------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------------
HEADER_SYNONYMS: dict[str, list[str]] = {
    "value_date": ["תאריך ערך", "יום ערך", "value date"],
    "date": ["תאריך", "תאריך פעולה", "תאריך העסקה", "date"],
    "description": ["תיאור", "תאור", "תיאור הפעולה", "תיאור פעולה", "פרטים", "הפעולה", "פעולה", "description", "details"],
    "reference": ["אסמכתא", "אסמכתה", "מס אסמכתא", "מספר אסמכתא", "reference", "ref"],
    "credit": ["זכות", "בזכות", "סכום זכות", "credit"],
    "debit": ["חובה", "בחובה", "סכום חובה", "debit"],
    "amount": ["סכום", "סכום הפעולה", "זכות/חובה", "amount"],
    "balance": ["יתרה", "היתרה", "יתרה בשח", "יתרה לאחר פעולה", "balance"],
}
DATE_FORMATS = ("%d/%m/%Y", "%d/%m/%y", "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d-%m-%Y", "%d-%m-%y")
MAX_HEADER_SCAN = 20


def _norm_header(value: object) -> str:
    text = str(value if value is not None else "").strip().lower()
    text = re.sub(r"\([^)]*\)", "", text)                       # "(₪)"
    text = re.sub(r"[\"'׳״₪.:]", "", text)
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class ParsedRow:
    line_no: int
    value_date: date
    amount_agorot: int
    description: str
    reference: str | None
    balance_after_agorot: int | None

    def fingerprint(self) -> tuple:
        return (self.value_date, self.amount_agorot, self.reference or "", _norm(self.description),
                self.balance_after_agorot)


@dataclass
class ParsedStatement:
    rows: list[ParsedRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skipped: int = 0
    mapping: dict[str, int] = field(default_factory=dict)


def _read_table(data: bytes, filename: str) -> list[list[object]]:
    name = (filename or "").lower()
    if name.endswith(".xlsx") or data[:2] == b"PK":
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = workbook.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    text = None
    for encoding in ("utf-8-sig", "cp1255", "iso-8859-8"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise BillingError("לא ניתן לקרוא את הקובץ (קידוד לא מוכר)")
    lines = [line for line in text.splitlines() if line.strip()]
    sample = lines[:MAX_HEADER_SCAN]
    delimiter = max((",", ";", "\t", "|"), key=lambda d: sum(line.count(d) for line in sample))
    return [list(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def detect_mapping(table: list[list[object]]) -> tuple[int, dict[str, int]]:
    """Find the header row and the column of every known field.
    Returns (index of the header row, {field: column index})."""
    best: tuple[int, dict[str, int]] = (-1, {})
    for index, row in enumerate(table[:MAX_HEADER_SCAN]):
        cells = [_norm_header(c) for c in row]
        found: dict[str, int] = {}
        for column, cell in enumerate(cells):
            if not cell:
                continue
            for field_name, names in HEADER_SYNONYMS.items():
                if field_name in found:
                    continue
                if cell in [_norm_header(n) for n in names]:
                    found[field_name] = column
                    break
        if len(found) > len(best[1]):
            best = (index, found)
    return best


def _parse_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    text = text.split(" ")[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _cell(row: list[object], column: int | None) -> object:
    if column is None or column >= len(row):
        return None
    value = row[column]
    return None if value is None or str(value).strip() == "" else value


def _money(value: object) -> int:
    return common.to_agorot(value)          # a float cell is written out in full there, never as 1e-05


def parse_statement(data: bytes, filename: str = "", mapping: dict[str, str | int] | None = None) -> ParsedStatement:
    """Read a bank statement file into rows (oldest first). `mapping` overrides the
    detected columns: {"date": "תאריך", "credit": 4, ...} (header text or column index).
    Fields: date, value_date, description, reference, credit, debit, amount, balance."""
    parsed = ParsedStatement()
    try:
        table = _read_table(data, filename)
    except BillingError as exc:
        parsed.errors.append(str(exc))
        return parsed
    except Exception as exc:  # noqa: BLE001 - a broken Excel/CSV file is a user error, not a crash
        parsed.errors.append(f"לא ניתן לקרוא את הקובץ: {type(exc).__name__}")
        return parsed
    header_index, columns = detect_mapping(table)
    if mapping:
        named = {_norm_header(t) for t in mapping.values() if not isinstance(t, int)}
        if named:                       # the header row is the first one that holds the named columns
            for index, row in enumerate(table[:MAX_HEADER_SCAN]):
                if named <= {_norm_header(c) for c in row}:
                    if index != header_index:
                        header_index, columns = index, {}
                    break
        elif header_index < 0:
            header_index = 0
        header_cells = [_norm_header(c) for c in table[header_index]] if header_index >= 0 else []
        for field_name, target in mapping.items():
            if field_name not in HEADER_SYNONYMS:
                parsed.errors.append(f"שדה מיפוי לא מוכר: {field_name}")
            elif isinstance(target, int):
                columns[field_name] = target
            elif _norm_header(target) in header_cells:
                columns[field_name] = header_cells.index(_norm_header(target))
            else:
                parsed.errors.append(f"העמודה \"{target}\" לא נמצאה בקובץ")
    date_column = columns.get("value_date", columns.get("date"))
    has_amount = "amount" in columns or "credit" in columns or "debit" in columns
    if date_column is None or not has_amount or "description" not in columns:
        parsed.errors.append("לא זוהו עמודות תאריך, תיאור וסכום (או זכות/חובה) בקובץ. אפשר להגדיר מיפוי עמודות ידני.")
        return parsed
    if parsed.errors:
        return parsed
    parsed.mapping = columns

    for offset, row in enumerate(table[header_index + 1:], start=header_index + 2):
        raw_date = _cell(row, date_column)
        if raw_date is None and "date" in columns:
            raw_date = _cell(row, columns["date"])
        value_date = _parse_date(raw_date)
        if value_date is None:
            parsed.skipped += 1                     # blank line, sub-total, footer
            continue
        try:
            if "amount" in columns and _cell(row, columns["amount"]) is not None:
                amount = _money(_cell(row, columns["amount"]))
            else:
                credit = _cell(row, columns.get("credit"))
                debit = _cell(row, columns.get("debit"))
                if credit is None and debit is None:
                    raise BillingError("אין סכום")
                amount = (abs(_money(credit)) if credit is not None else 0) - (abs(_money(debit)) if debit is not None else 0)
            balance_raw = _cell(row, columns.get("balance"))
            balance = _money(balance_raw) if balance_raw is not None else None
        except BillingError:
            parsed.errors.append(f"שורה {offset}: סכום לא תקין")
            continue
        if amount == 0:
            parsed.skipped += 1
            continue
        reference = _cell(row, columns.get("reference"))
        if isinstance(reference, float) and reference.is_integer():
            reference = int(reference)
        parsed.rows.append(ParsedRow(
            line_no=offset, value_date=value_date, amount_agorot=amount,
            description=str(_cell(row, columns["description"]) or "").strip()[:500],
            reference=str(reference).strip()[:100] if reference is not None else None,
            balance_after_agorot=balance))
    if len(parsed.rows) > 1 and parsed.rows[0].value_date > parsed.rows[-1].value_date:
        parsed.rows.reverse()                       # the bank listed the newest line first
    return parsed


# ----------------------------------------------------------------------------
# Import
# ----------------------------------------------------------------------------
@dataclass
class ImportResult:
    batch_id: str = ""
    rows_in_file: int = 0
    inserted: int = 0
    duplicates: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    transaction_ids: list[int] = field(default_factory=list)
    match: MatchResult | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class MatchResult:
    matched: list[int] = field(default_factory=list)        # bank transaction ids
    unmatched: list[int] = field(default_factory=list)
    payments_created: list[int] = field(default_factory=list)
    reasons: dict[int, str] = field(default_factory=dict)   # unmatched id -> why


def import_statement(db: Session, building_id: int, data: bytes, filename: str = "", *,
                     mapping: dict[str, str | int] | None = None, match: bool = True) -> ImportResult:
    """Import a statement file. Any error in the file means nothing is written.
    New lines are stored as `unmatched` and then auto_match() runs on the building."""
    building = common.get_building(db, building_id)
    result = ImportResult(batch_id=hashlib.sha256(data).hexdigest()[:16])
    parsed = parse_statement(data, filename, mapping)
    result.rows_in_file, result.skipped = len(parsed.rows), parsed.skipped
    if not parsed.errors and not parsed.rows:
        parsed.errors.append("לא נמצאו תנועות בקובץ")
    if parsed.errors:
        result.errors = parsed.errors
        return result

    first, last = min(r.value_date for r in parsed.rows), max(r.value_date for r in parsed.rows)
    existing = Counter(
        (t.value_date, t.amount_agorot, t.reference or "", _norm(t.description or ""), t.balance_after_agorot)
        for t in db.scalars(select(BankTransaction).where(
            BankTransaction.building_id == building_id, BankTransaction.value_date >= first,
            BankTransaction.value_date <= last)))
    had_transactions = db.scalar(select(BankTransaction.id).where(BankTransaction.building_id == building_id).limit(1)) is not None
    if not had_transactions and building.opening_bank_balance_agorot is None and parsed.rows[0].balance_after_agorot is not None:
        building.opening_bank_balance_agorot = parsed.rows[0].balance_after_agorot - parsed.rows[0].amount_agorot

    for row in parsed.rows:
        key = row.fingerprint()
        if existing[key] > 0:
            existing[key] -= 1
            result.duplicates += 1
            continue
        tx = BankTransaction(building_id=building_id, value_date=row.value_date, amount_agorot=row.amount_agorot,
                             description=row.description, reference=row.reference,
                             balance_after_agorot=row.balance_after_agorot, import_batch_id=result.batch_id,
                             match_status=BankMatchStatus.UNMATCHED)
        db.add(tx)
        db.flush()
        result.transaction_ids.append(tx.id)
        result.inserted += 1
    audit.record(db, action="bank_statement_imported", entity="bank_transactions", building_id=building_id,
                 after={"batch_id": result.batch_id, "filename": (filename or "")[:200], "inserted": result.inserted,
                        "duplicates": result.duplicates})
    if match:
        result.match = auto_match(db, building_id)
    return result


# ----------------------------------------------------------------------------
# Matching
# ----------------------------------------------------------------------------
SETTLEMENT_WORDS = ("סליקה", "משולם", "grow", "זיכוי אשראי", "כרטיסי אשראי")
BANK_FEE_WORDS = ("עמלת", "עמלה", "עמלות", "דמי ניהול חשבון")
BANK_FEE_MAX_AGOROT = 20_000
SETTLEMENT_TRANSFER_FEE_AGOROT = 1_690       # plan 5.5: charged on a pay-out below 5,000 NIS
UNIT_NUMBER_RE = re.compile(
    r"(?<![\wא-ת])(?:[בלמהוש]?דירה|[בלמהוש]?דירת|ד\.|ד'|apt\.?|unit)\s*(?:מס'?|מספר|#)?\s*(\d{1,4})(?!\d)", re.I)
EXPENSE_WINDOW_DAYS = 120
MANUAL_WINDOW_DAYS = 14
CHEQUE_WORDS = {"שיק", "שיקים", "שק", "המחאה", "המחאות"}


def _norm(text: str) -> str:
    text = re.sub(r"[\"'׳״`.,;:()\[\]/\\\-_*]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    return {t for t in _norm(text).split(" ") if len(t) >= 2}


HEBREW_PREFIXES = "מלובהש"


def _description_tokens(text: str) -> set[str]:
    """Tokens of a bank description, plus each word without a one-letter Hebrew prefix
    ("מדנה" also counts as "דנה"), because banks print "העברה מדנה לוי"."""
    tokens = _tokens(text)
    return tokens | {t[1:] for t in tokens if len(t) >= 3 and t[0] in HEBREW_PREFIXES}


def _linked_payment_ids(db: Session, building_id: int) -> set[int]:
    return set(db.scalars(select(BankTransaction.matched_payment_id).where(
        BankTransaction.building_id == building_id, BankTransaction.matched_payment_id.is_not(None))))


def _linked_expense_ids(db: Session, building_id: int) -> set[int]:
    return set(db.scalars(select(BankTransaction.matched_expense_id).where(
        BankTransaction.building_id == building_id, BankTransaction.matched_expense_id.is_not(None))))


def _noon(d: date) -> datetime:
    return local_to_utc(d, time(12, 0))


@dataclass
class _UnitInfo:
    unit: Unit
    people: list[Person]
    expected: set[int]


def _unit_infos(db: Session, building_id: int) -> list[_UnitInfo]:
    today = local_today()
    infos = []
    for unit in db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id)):
        people = list(db.scalars(
            select(Person).join(UnitPerson, UnitPerson.person_id == Person.id)
            .where(UnitPerson.unit_id == unit.id, (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))
            .order_by(UnitPerson.id)))
        infos.append(_UnitInfo(unit=unit, people=people, expected=_expected_amounts(db, unit)))
    return infos


def _expected_amounts(db: Session, unit: Unit) -> set[int]:
    """Amounts this unit is likely to transfer: its balance, a single open charge, the monthly fee."""
    amounts = {unit.monthly_fee_agorot or 0, payments.unit_balance(db, unit.id)}
    for charge in payments.open_charges(db, unit.id):
        amounts.add(payments.charge_balance(db, charge))
    return {a for a in amounts if a > 0}


def _identify_unit(tx: BankTransaction, infos: list[_UnitInfo]) -> tuple[_UnitInfo | None, Person | None, str]:
    """Which unit sent this transfer? Returns (unit info, the person named, reason when not found)."""
    description = tx.description or ""
    tokens = _description_tokens(description)
    numbers = {m.group(1).lstrip("0") or "0" for m in UNIT_NUMBER_RE.finditer(description)}
    by_number = [i for i in infos if (i.unit.number or "").strip().lstrip("0") in numbers] if len(numbers) == 1 else []
    full: dict[int, tuple[_UnitInfo, Person]] = {}
    partial: dict[int, tuple[_UnitInfo, Person]] = {}
    for info in infos:
        for person in info.people:
            name_tokens = _tokens(person.full_name)
            if len(name_tokens) >= 2 and name_tokens <= tokens:
                full.setdefault(info.unit.id, (info, person))
            elif name_tokens & tokens:
                partial.setdefault(info.unit.id, (info, person))
    if len(numbers) > 1:
        return None, None, "כמה מספרי דירה בתיאור"
    if by_number:
        info = by_number[0]
        if full and info.unit.id not in full:
            return None, None, "מספר הדירה והשם בתיאור אינם תואמים"
        person = (full.get(info.unit.id) or partial.get(info.unit.id) or (None, None))[1]
        return info, person, ""
    if numbers:
        return None, None, "מספר הדירה בתיאור אינו קיים בבניין"
    if full:
        candidates = list(full.values())
        if len(candidates) > 1:
            candidates = [c for c in candidates if tx.amount_agorot in c[0].expected]
        if len(candidates) == 1:
            return candidates[0][0], candidates[0][1], ""
        return None, None, "השם מתאים ליותר מדירה אחת"
    if partial:
        candidates = [c for c in partial.values() if tx.amount_agorot in c[0].expected]
        if len(candidates) == 1:
            return candidates[0][0], candidates[0][1], ""
        return None, None, "זיהוי חלקי בלבד של שם המשלם"
    return None, None, "לא זוהה משלם"


def _match_settlement(db: Session, tx: BankTransaction) -> bool:
    """A pay-out of the clearing company: find the run of whole months of card/Bit
    payments whose net (gross minus fees) equals the line, with or without the
    provider's small-transfer fee."""
    unsettled = [p for p in db.scalars(select(Payment).where(
        Payment.building_id == tx.building_id, Payment.source == PaymentSource.WEBHOOK,
        Payment.method.in_([PaymentMethod.CARD, PaymentMethod.BIT]),
        Payment.settled_bank_transaction_id.is_(None)).order_by(Payment.received_at, Payment.id))
        if to_local(p.received_at).date() <= tx.value_date]
    if not unsettled:
        return False
    months: dict[str, list[Payment]] = {}
    for payment in unsettled:
        months.setdefault(to_local(payment.received_at).strftime("%Y-%m"), []).append(payment)
    keys = sorted(months)
    for transfer_fee in (0, SETTLEMENT_TRANSFER_FEE_AGOROT):
        for start in range(len(keys)):
            for end in range(start, len(keys)):
                group = [p for key in keys[start:end + 1] for p in months[key]]
                net = sum(p.amount_agorot - (p.fee_agorot or 0) for p in group)
                if net - transfer_fee != tx.amount_agorot:
                    continue
                for payment in group:
                    payment.settled_bank_transaction_id = tx.id
                if transfer_fee:
                    fee = Expense(building_id=tx.building_id, category=common.CLEARING_FEE_CATEGORY,
                                  amount_agorot=transfer_fee, vat_included=True, invoice_number=f"transfer:{tx.id}",
                                  invoice_date=tx.value_date, status=ExpenseStatus.PAID, paid_at=_noon(tx.value_date))
                    db.add(fee)
                    db.flush()
                    tx.matched_expense_id = fee.id
                tx.match_status = BankMatchStatus.AUTO
                db.flush()
                return True
    return False


def _find_manual_payment(db: Session, tx: BankTransaction, unit_id: int | None, linked: set[int]) -> Payment | None:
    """A payment the committee already reported by hand that this bank line now confirms
    (a deposited cheque, a transfer the resident showed a confirmation for). Linking it
    avoids counting the money twice. Deliberately narrow, because a wrong link would
    swallow a real payment:
    - only cheques and transfers (reported cash is not expected to show up line by line);
    - the bank line must come up to MANUAL_WINDOW_DAYS after the report (or 3 days before);
    - when the line names a unit, only a reported TRANSFER of that unit;
    - when it names nobody, only if exactly one reported payment fits."""
    methods = [PaymentMethod.BANK_TRANSFER] if unit_id is not None else [PaymentMethod.BANK_TRANSFER, PaymentMethod.CHEQUE]
    if unit_id is None and (_tokens(tx.description or "") & CHEQUE_WORDS or "צ'ק" in (tx.description or "")):
        methods = [PaymentMethod.CHEQUE]
    candidates = [p for p in db.scalars(select(Payment).where(
        Payment.building_id == tx.building_id, Payment.source == PaymentSource.MANUAL,
        Payment.amount_agorot == tx.amount_agorot, Payment.method.in_(methods)).order_by(Payment.received_at, Payment.id))
        if p.id not in linked and payments.find_reversal(db, p.id) is None
        and -3 <= (tx.value_date - to_local(p.received_at).date()).days <= MANUAL_WINDOW_DAYS]
    if unit_id is not None:
        candidates = [p for p in candidates if p.unit_id == unit_id]
        return candidates[0] if candidates else None
    return candidates[0] if len(candidates) == 1 else None


def _match_credit(db: Session, tx: BankTransaction, infos: list[_UnitInfo], linked: set[int],
                  result: MatchResult) -> str:
    description = _norm(tx.description or "")
    looks_like_settlement = any(word in description for word in SETTLEMENT_WORDS)
    if looks_like_settlement and _match_settlement(db, tx):
        return ""
    info, person, reason = _identify_unit(tx, infos)
    if looks_like_settlement and info is None:
        return "זיכוי סליקה שאינו תואם לתשלומים שנרשמו"
    manual = _find_manual_payment(db, tx, info.unit.id if info else None, linked)
    if manual is not None:
        tx.matched_payment_id, tx.match_status = manual.id, BankMatchStatus.AUTO
        linked.add(manual.id)
        return ""
    if info is None:
        return reason
    payment = payments.record_payment(
        db, building_id=tx.building_id, unit_id=info.unit.id, amount_agorot=tx.amount_agorot,
        method=PaymentMethod.BANK_TRANSFER.value, source=PaymentSource.BANK_MATCH.value,
        received_at=_noon(tx.value_date), payer_person_id=person.id if person else None)
    tx.matched_payment_id, tx.match_status = payment.id, BankMatchStatus.AUTO
    linked.add(payment.id)
    result.payments_created.append(payment.id)
    info.expected = _expected_amounts(db, info.unit)
    return ""


def _match_debit(db: Session, tx: BankTransaction, linked: set[int]) -> str:
    amount = -tx.amount_agorot
    description = _norm(tx.description or "")
    candidates = [e for e in db.scalars(select(Expense).where(
        Expense.building_id == tx.building_id, Expense.amount_agorot == amount,
        Expense.status.in_([ExpenseStatus.APPROVED, ExpenseStatus.IN_PAYMENT_BATCH, ExpenseStatus.PAID]),
        Expense.category != common.CLEARING_FEE_CATEGORY).order_by(Expense.invoice_date, Expense.id))
        if e.id not in linked
        and (e.invoice_date is None or -10 <= (tx.value_date - e.invoice_date).days <= EXPENSE_WINDOW_DAYS)]
    chosen: Expense | None = None
    if candidates:
        def vendor_named(expense: Expense) -> bool:
            vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
            if vendor is None:
                return False
            name = _norm(vendor.name)
            return bool(name) and (name in description or any(len(t) >= 4 and t in description for t in name.split(" ")))

        by_reference = [e for e in candidates if e.invoice_number and tx.reference
                        and _norm(e.invoice_number) and _norm(e.invoice_number) in _norm(tx.reference)]
        by_vendor = [e for e in candidates if vendor_named(e)]
        if by_reference:
            chosen = by_reference[0]
        elif by_vendor:
            chosen = by_vendor[0]                       # the oldest unpaid invoice of that vendor
        elif len(candidates) == 1:
            chosen = candidates[0]
    if chosen is not None:
        if chosen.status != ExpenseStatus.PAID:
            expenses.mark_expense_paid(db, chosen.id, _noon(tx.value_date))
        tx.matched_expense_id, tx.match_status = chosen.id, BankMatchStatus.AUTO
        linked.add(chosen.id)
        return ""
    if amount <= BANK_FEE_MAX_AGOROT and any(word in description for word in BANK_FEE_WORDS):
        fee = Expense(building_id=tx.building_id, category=common.BANK_FEE_CATEGORY, amount_agorot=amount,
                      vat_included=True, invoice_number=tx.reference, invoice_date=tx.value_date,
                      status=ExpenseStatus.PAID, paid_at=_noon(tx.value_date))
        db.add(fee)
        db.flush()
        tx.matched_expense_id, tx.match_status = fee.id, BankMatchStatus.AUTO
        linked.add(fee.id)
        return ""
    return "לא נמצאה הוצאה מאושרת בסכום הזה" if not candidates else "כמה הוצאות מתאימות לסכום הזה"


def auto_match(db: Session, building_id: int) -> MatchResult:
    """Try to match every `unmatched` bank line of the building, oldest first."""
    common.get_building(db, building_id)
    result = MatchResult()
    pending = db.scalars(select(BankTransaction).where(
        BankTransaction.building_id == building_id, BankTransaction.match_status == BankMatchStatus.UNMATCHED)
        .order_by(BankTransaction.value_date, BankTransaction.id)).all()
    if not pending:
        return result
    infos = _unit_infos(db, building_id)
    linked_payments = _linked_payment_ids(db, building_id)
    linked_expenses = _linked_expense_ids(db, building_id)
    with audit.actor("system:bank_match"):
        for tx in pending:
            if tx.amount_agorot > 0:
                reason = _match_credit(db, tx, infos, linked_payments, result)
            else:
                reason = _match_debit(db, tx, linked_expenses)
            db.flush()
            if tx.match_status == BankMatchStatus.UNMATCHED:
                result.unmatched.append(tx.id)
                result.reasons[tx.id] = reason
            else:
                result.matched.append(tx.id)
    return result


# ----------------------------------------------------------------------------
# The manual queue
# ----------------------------------------------------------------------------
def unmatched_queue(db: Session, building_id: int) -> list[BankTransaction]:
    return list(db.scalars(select(BankTransaction).where(
        BankTransaction.building_id == building_id, BankTransaction.match_status == BankMatchStatus.UNMATCHED)
        .order_by(BankTransaction.value_date, BankTransaction.id)))


def waiting_queue(db: Session, building_id: int) -> list[BankTransaction]:
    """The unmatched lines that wait for a person today. A line dated in the future is not in the
    books yet (the reconciliation leaves it out as well), so nobody is asked about it before its day."""
    today = local_today()
    return [tx for tx in unmatched_queue(db, building_id) if tx.value_date <= today]


def _get_unmatched(db: Session, building_id: int, transaction_id: int) -> BankTransaction:
    tx = db.get(BankTransaction, transaction_id)
    if tx is None or tx.building_id != building_id:
        raise BillingError("the bank line does not belong to this building")
    if tx.match_status != BankMatchStatus.UNMATCHED:
        raise BillingError("the bank line is already matched")
    return tx


def match_to_unit(db: Session, building_id: int, transaction_id: int, unit_id: int) -> Payment:
    """Manual identification of an incoming transfer: record the payment for the unit."""
    tx = _get_unmatched(db, building_id, transaction_id)
    if tx.amount_agorot <= 0:
        raise BillingError("only an incoming transfer can be matched to a unit")
    common.get_unit(db, unit_id, building_id)
    payment = payments.record_payment(
        db, building_id=building_id, unit_id=unit_id, amount_agorot=tx.amount_agorot,
        method=PaymentMethod.BANK_TRANSFER.value, source=PaymentSource.BANK_MATCH.value,
        received_at=_noon(tx.value_date))
    tx.matched_payment_id, tx.match_status = payment.id, BankMatchStatus.MANUAL
    db.flush()
    return payment


def match_to_payment(db: Session, building_id: int, transaction_id: int, payment_id: int) -> BankTransaction:
    """Manual link of a bank line to a payment that was already recorded (a deposited cheque)."""
    tx = _get_unmatched(db, building_id, transaction_id)
    payment = db.get(Payment, payment_id)
    if payment is None or payment.building_id != building_id:
        raise BillingError("the payment does not belong to this building")
    if payment.amount_agorot != tx.amount_agorot:
        raise BillingError("the amounts differ")
    if payment.id in _linked_payment_ids(db, building_id) or payment.settled_bank_transaction_id is not None:
        raise BillingError("the payment is already matched to a bank line")
    tx.matched_payment_id, tx.match_status = payment.id, BankMatchStatus.MANUAL
    db.flush()
    return tx


def match_to_expense(db: Session, building_id: int, transaction_id: int, expense_id: int) -> BankTransaction:
    tx = _get_unmatched(db, building_id, transaction_id)
    expense = db.get(Expense, expense_id)
    if expense is None or expense.building_id != building_id:
        raise BillingError("the expense does not belong to this building")
    if expense.amount_agorot != -tx.amount_agorot:
        raise BillingError("the amounts differ")
    if expense.id in _linked_expense_ids(db, building_id):
        raise BillingError("the expense is already matched to a bank line")
    if expense.status != ExpenseStatus.PAID:
        expenses.mark_expense_paid(db, expense.id, _noon(tx.value_date))
    tx.matched_expense_id, tx.match_status = expense.id, BankMatchStatus.MANUAL
    db.flush()
    return tx


def ignore_transaction(db: Session, building_id: int, transaction_id: int, reason: str) -> BankTransaction:
    """Mark a line as not belonging to the books (a transfer between the building's own
    accounts, a bank correction). It stays in the bank reconciliation as an open item."""
    tx = _get_unmatched(db, building_id, transaction_id)
    if not (reason or "").strip():
        raise BillingError("ignoring a bank line needs a reason")
    tx.match_status = BankMatchStatus.IGNORED
    audit.record(db, action="bank_line_ignored", entity="bank_transactions", entity_id=tx.id,
                 building_id=building_id, after={"reason": reason.strip()[:300]})
    db.flush()
    return tx
