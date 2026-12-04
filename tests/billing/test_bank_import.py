"""Criterion 6: the three sample statements (tests/billing/samples/, three different
layouts) are imported; at least 90% of the residents' transfers are matched
automatically, the rest stay unmatched, and nothing is matched twice."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.billing import bank_import, charges, common, expenses, ledger, payments
from app.billing.common import BillingError
from app.core import models as m
from app.core import timeutil
from tests.billing import make_bank_samples
from tests.billing.conftest import FEE, chair_of, local, make_vendors, unit_by_number, units_of

SAMPLES = Path(__file__).resolve().parent / "samples"
FILES = sorted(make_bank_samples.FILES)
SETTLEMENT_WORD = "סליקה"


@pytest.fixture
def january(db, bld):
    """The test building on 12.1.2027: January charged, three card payments from late
    December (a special charge) waiting for the clearing pay-out, and three approved
    vendor invoices."""
    with timeutil.frozen_time(datetime(2026, 12, 28, 12, 0)):
        late = [unit_by_number(db, bld, number) for number in (22, 23, 24)]
        charges.create_special_charges(db, bld.id, "2026-12", "מפתחות לדלת הכניסה", per_unit_agorot=FEE,
                                       unit_ids=[u.id for u in late])
        for unit in late:
            payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE, method="card",
                                    source="webhook", fee_agorot=610, provider_payment_id=f"dec_{unit.number}",
                                    send_receipt=False)
        charges.create_monthly_charges(db, bld.id, "2027-01")
        vendors = make_vendors(db)
        chair = chair_of(db, bld)
        for trade, amount, invoice in (("cleaning", 180_000, "INV-101"), ("gardening", 60_000, "INV-202"),
                                       ("elevator", 45_000, "INV-303")):
            expense = expenses.record_expense(db, bld.id, category=trade, amount_agorot=amount, vendor_id=vendors[trade].id,
                                              invoice_number=invoice, invoice_date=date(2026, 12, 31))
            expenses.approve_expense(db, expense.id, chair.id)
    db.commit()
    timeutil.set_clock(lambda: local(2027, 1, 12, 9))
    return bld


def is_resident_transfer(tx: m.BankTransaction) -> bool:
    return tx.amount_agorot > 0 and SETTLEMENT_WORD not in (tx.description or "")


def test_the_committed_sample_files_are_what_the_generator_produces():
    for name, build in make_bank_samples.FILES.items():
        assert (SAMPLES / name).is_file() and (SAMPLES / name).stat().st_size > 500
        if name.endswith(".csv"):                       # xlsx bytes carry a timestamp
            assert (SAMPLES / name).read_bytes() == build()


def test_the_three_samples_really_have_different_layouts():
    parsed = {name: bank_import.parse_statement((SAMPLES / name).read_bytes(), name) for name in FILES}
    mappings = [tuple(sorted(p.mapping)) for p in parsed.values()]
    assert len(set(mappings)) == 3
    assert "amount" in parsed["bank_c_signed_cp1255.csv"].mapping and "credit" in parsed["bank_a_debit_credit.csv"].mapping
    assert "value_date" in parsed["bank_b_title_block.xlsx"].mapping
    for statement in parsed.values():
        assert statement.errors == [] and len(statement.rows) == 30
        assert statement.rows[0].value_date <= statement.rows[-1].value_date            # always oldest first
        assert sum(r.amount_agorot for r in statement.rows) == 24 * FEE + 3 * (FEE - 610) - 323_750
        assert statement.rows[-1].balance_after_agorot == 1_000_000 + sum(r.amount_agorot for r in statement.rows)


@pytest.mark.parametrize("filename", FILES)
def test_sample_statement_is_matched_automatically(db, january, filename):
    bld = january
    result = bank_import.import_statement(db, bld.id, (SAMPLES / filename).read_bytes(), filename)
    db.commit()
    assert result.ok and result.inserted == 30 and result.duplicates == 0

    lines = db.scalars(select(m.BankTransaction).where(m.BankTransaction.building_id == bld.id)).all()
    transfers = [t for t in lines if is_resident_transfer(t)]
    matched = [t for t in transfers if t.match_status == m.BankMatchStatus.AUTO]
    unmatched = [t for t in transfers if t.match_status == m.BankMatchStatus.UNMATCHED]
    assert len(transfers) == 24
    assert len(matched) / len(transfers) >= 0.90                       # the criterion
    assert len(matched) == 22 and len(unmatched) == 2                  # the two that cannot be told apart
    assert {t.description for t in unmatched} == {"העברה כהן", "העברה מחברת נכסי הצפון בעמ"}
    assert all(t.matched_payment_id is None for t in unmatched)
    assert set(result.match.reasons.values()) >= {"זיהוי חלקי בלבד של שם המשלם", "לא זוהה משלם"}

    # every matched transfer created exactly one payment, for the right unit, with a receipt
    payment_ids = [t.matched_payment_id for t in matched]
    assert len(set(payment_ids)) == len(payment_ids) == 22              # no double matching
    paid_units = set()
    for tx in matched:
        payment = db.get(m.Payment, tx.matched_payment_id)
        assert (payment.amount_agorot, payment.method, payment.source) == (tx.amount_agorot, m.PaymentMethod.BANK_TRANSFER,
                                                                           m.PaymentSource.BANK_MATCH)
        assert payment.receipt_id is not None and timeutil.to_local(payment.received_at).date() == tx.value_date
        paid_units.add(db.get(m.Unit, payment.unit_id).number)
    assert paid_units == {str(n) for n in range(1, 25)} - {"14", "20"}  # each transfer reached its own unit
    for number in range(1, 25):
        expected = FEE if number in (14, 20) else 0
        assert payments.unit_balance(db, unit_by_number(db, bld, number).id) == expected

    # the clearing pay-out is matched to the three December card payments (net of fees)
    settlement = next(t for t in lines if SETTLEMENT_WORD in t.description)
    assert settlement.match_status == m.BankMatchStatus.AUTO and settlement.amount_agorot == 3 * (FEE - 610)
    settled = db.scalars(select(m.Payment).where(m.Payment.settled_bank_transaction_id == settlement.id)).all()
    assert sorted(p.provider_payment_id for p in settled) == ["dec_22", "dec_23", "dec_24"]

    # vendor payments are matched to the approved expenses and mark them paid; the fee is booked
    debits = {t.description: t for t in lines if t.amount_agorot < 0}
    assert len(debits) == 5
    matched_expenses = [t.matched_expense_id for t in debits.values() if t.matched_expense_id is not None]
    assert len(matched_expenses) == len(set(matched_expenses)) == 4
    for expense in db.scalars(select(m.Expense).where(m.Expense.vendor_id.is_not(None))):
        assert expense.status == m.ExpenseStatus.PAID and expense.id in matched_expenses
    bank_fee = db.scalars(select(m.Expense).where(m.Expense.category == common.BANK_FEE_CATEGORY)).one()
    assert bank_fee.amount_agorot == 1_250
    electricity = debits["חברת החשמל לישראל"]
    assert electricity.match_status == m.BankMatchStatus.UNMATCHED       # nobody recorded that invoice

    # matching again, and importing the same file again, changes nothing
    counts = (db.scalar(select(func.count()).select_from(m.Payment)), db.scalar(select(func.count()).select_from(m.Expense)))
    again = bank_import.auto_match(db, bld.id)
    assert again.matched == [] and len(again.unmatched) == 3
    second = bank_import.import_statement(db, bld.id, (SAMPLES / filename).read_bytes(), filename)
    db.commit()
    assert (second.inserted, second.duplicates) == (0, 30)
    assert counts == (db.scalar(select(func.count()).select_from(m.Payment)), db.scalar(select(func.count()).select_from(m.Expense)))
    assert db.scalar(select(func.count()).select_from(m.BankTransaction)) == 30

    # the books and the bank agree (criterion 7 on this scenario)
    rec = ledger.reconcile(db, bld.id)
    assert rec.opening_agorot == 1_000_000
    assert rec.difference_agorot == 0 and rec.statement_gap_agorot == 0 and rec.balanced
    assert rec.unmatched_bank_agorot == 2 * FEE - 37_500 and rec.unmatched_bank_lines == 3
    assert rec.undeposited_agorot == 0 and rec.in_transit_agorot == 0 and rec.expenses_not_in_bank_agorot == 0
    for payment in db.scalars(select(m.Payment)):
        assert payments.allocated_total(db, payment.id) == payment.amount_agorot


def test_overlapping_statement_adds_only_new_lines(db, january):
    bld = january
    full = (SAMPLES / "bank_a_debit_credit.csv").read_text(encoding="utf-8-sig").splitlines()
    first_half = "\n".join(full[:16]).encode("utf-8")
    assert bank_import.import_statement(db, bld.id, first_half, "part.csv").inserted == 15
    result = bank_import.import_statement(db, bld.id, "\n".join(full).encode("utf-8"), "all.csv")
    assert (result.inserted, result.duplicates) == (15, 15)
    assert db.scalar(select(func.count()).select_from(m.BankTransaction)) == 30
    assert ledger.reconcile(db, bld.id).balanced


def test_the_manual_queue(db, january):
    bld = january
    bank_import.import_statement(db, bld.id, (SAMPLES / "bank_a_debit_credit.csv").read_bytes(), "a.csv")
    queue = {t.description: t for t in bank_import.unmatched_queue(db, bld.id)}
    assert len(queue) == 3
    unit14, unit20 = unit_by_number(db, bld, 14), unit_by_number(db, bld, 20)
    payment = bank_import.match_to_unit(db, bld.id, queue["העברה כהן"].id, unit14.id)
    assert queue["העברה כהן"].match_status == m.BankMatchStatus.MANUAL and payments.unit_balance(db, unit14.id) == 0
    assert payment.receipt_id is not None
    with pytest.raises(BillingError):                                   # already matched
        bank_import.match_to_unit(db, bld.id, queue["העברה כהן"].id, unit20.id)
    with pytest.raises(BillingError):                                   # a debit is not a resident payment
        bank_import.match_to_unit(db, bld.id, queue["חברת החשמל לישראל"].id, unit20.id)
    electricity = expenses.record_expense(db, bld.id, category="חשמל", amount_agorot=37_500, invoice_number="E-1")
    expenses.approve_expense(db, electricity.id, chair_of(db, bld).id)
    bank_import.match_to_expense(db, bld.id, queue["חברת החשמל לישראל"].id, electricity.id)
    assert electricity.status == m.ExpenseStatus.PAID
    bank_import.ignore_transaction(db, bld.id, queue["העברה מחברת נכסי הצפון בעמ"].id, "ממתין לבירור מול הבעלים")
    assert bank_import.unmatched_queue(db, bld.id) == []
    rec = ledger.reconcile(db, bld.id)
    assert rec.balanced and rec.unmatched_bank_agorot == FEE            # the ignored line stays an open item


def test_manual_queue_respects_building_isolation(db, january, two_buildings):
    bld = january
    bank_import.import_statement(db, bld.id, (SAMPLES / "bank_a_debit_credit.csv").read_bytes(), "a.csv")
    tx = bank_import.unmatched_queue(db, bld.id)[0]
    other = two_buildings["a"]
    with pytest.raises(BillingError):
        bank_import.match_to_unit(db, other.id, tx.id, units_of(db, other)[0].id)
    with pytest.raises(BillingError):
        bank_import.match_to_unit(db, bld.id, tx.id, units_of(db, other)[0].id)


def test_a_reported_cheque_is_linked_not_counted_twice(db, january):
    bld = january
    unit = unit_by_number(db, bld, 3)
    reported = payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE, method="cheque",
                                       source="manual", received_at=local(2027, 1, 4), send_receipt=False)
    data = "תאריך,תיאור,זכות,חובה\n06/01/2027,הפקדת שיק,350.00,\n".encode()
    result = bank_import.import_statement(db, bld.id, data, "cheque.csv")
    tx = db.get(m.BankTransaction, result.transaction_ids[0])
    assert tx.matched_payment_id == reported.id and tx.match_status == m.BankMatchStatus.AUTO
    assert db.scalar(select(func.count()).select_from(m.Payment).where(m.Payment.unit_id == unit.id,
                                                                      m.Payment.method == m.PaymentMethod.CHEQUE)) == 1
    assert payments.unit_balance(db, unit.id) == 0


def test_conflicting_unit_number_and_name_stay_unmatched(db, january):
    bld = january
    data = ("תאריך,תיאור,סכום\n05/01/2027,העברה מדנה לוי דירה 7,350.00\n"        # the name belongs to unit 1
            "05/01/2027,העברה דירה 99,350.00\n05/01/2027,ריבית זכות,0.45\n").encode()
    result = bank_import.import_statement(db, bld.id, data, "x.csv")
    assert result.inserted == 3 and result.match.matched == []
    assert set(result.match.reasons.values()) == {"מספר הדירה והשם בתיאור אינם תואמים",
                                                  "מספר הדירה בתיאור אינו קיים בבניין", "לא זוהה משלם"}
    assert db.scalar(select(func.count()).select_from(m.Payment).where(m.Payment.source == m.PaymentSource.BANK_MATCH)) == 0


def test_same_owner_of_two_units_is_resolved_by_amount_or_left_unmatched(db, bld):
    units = units_of(db, bld)
    owner = common.owners_of(db, units[0].id)[0]
    db.add(m.UnitPerson(unit_id=units[1].id, person_id=owner.id, role=m.UnitRole.OWNER, is_payer=True))
    units[1].monthly_fee_agorot = 41_000
    db.flush()
    charges.create_monthly_charges(db, bld.id, "2027-01")
    data = "תאריך,תיאור,סכום\n05/01/2027,דנה לוי,410.00\n06/01/2027,דנה לוי,123.45\n".encode()
    result = bank_import.import_statement(db, bld.id, data, "x.csv")
    first, second = (db.get(m.BankTransaction, i) for i in result.transaction_ids)
    assert db.get(m.Payment, first.matched_payment_id).unit_id == units[1].id         # 410 is unit 2's fee
    assert second.match_status == m.BankMatchStatus.UNMATCHED


def test_bad_files_write_nothing(db, bld):
    cases = {
        "no header": b"hello,world\n1,2\n",
        "bad amount": "תאריך,תיאור,סכום\n05/01/2027,דירה 3,abc\n06/01/2027,דירה 4,350\n".encode(),
        "empty": "תאריך,תיאור,סכום\n".encode(),
        "not a spreadsheet": b"PK\x03\x04 this is not a real xlsx",
    }
    for label, data in cases.items():
        result = bank_import.import_statement(db, bld.id, data, "bad.xlsx" if label == "not a spreadsheet" else "bad.csv")
        assert not result.ok and result.errors, label
        assert db.scalar(select(func.count()).select_from(m.BankTransaction)) == 0, label
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 0


def test_explicit_column_mapping_and_amount_parsing(db, bld):
    data = "Posted;Narrative;In;Out\n05/01/2027;דירה 3;\"1,350.50\";\n06/01/2027;fee;;(12.30)\n".encode()
    assert not bank_import.parse_statement(data, "odd.csv").rows
    parsed = bank_import.parse_statement(data, "odd.csv", {"date": "Posted", "description": "Narrative", "credit": 2, "debit": 3})
    assert [(r.value_date, r.amount_agorot) for r in parsed.rows] == [(date(2027, 1, 5), 135_050), (date(2027, 1, 6), -1_230)]
    assert common.to_agorot("₪ 1,234.5") == 123_450 and common.to_agorot("120.00-") == -12_000
    assert common.to_agorot(repr(350.1)) == 35_010 and common.to_agorot("0.005") == 1
    with pytest.raises(BillingError):
        common.to_agorot("12.3.4")


def test_unit_number_patterns_and_a_resident_whose_name_looks_like_the_clearing_company(db, bld):
    found = {text: [match.group(1) for match in bank_import.UNIT_NUMBER_RE.finditer(text)] for text in (
        "העברה מדנה לוי דירה 7", "העב' מאת בר זיו ד.9", "דירה מס' 12", "apt 4", "Unit#15", "תשלום ועד בדירה 3",
        "ועד. 5", "מועד.3", "הדקל 12")}
    assert found == {"העברה מדנה לוי דירה 7": ["7"], "העב' מאת בר זיו ד.9": ["9"], "דירה מס' 12": ["12"], "apt 4": ["4"],
                     "Unit#15": ["15"], "תשלום ועד בדירה 3": ["3"], "ועד. 5": [], "מועד.3": [], "הדקל 12": []}
    # "משולם" is also a family name: when no pay-out fits, the line is still tried as a resident's transfer
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = unit_by_number(db, bld, 6)
    common.owners_of(db, unit.id)[0].full_name = "יעקב משולם"
    db.flush()
    data = "תאריך,תיאור,סכום\n05/01/2027,העברה מיעקב משולם,350.00\n06/01/2027,זיכוי סליקה משולם,999.99\n".encode()
    result = bank_import.import_statement(db, bld.id, data, "m.csv")
    first, second = (db.get(m.BankTransaction, i) for i in result.transaction_ids)
    assert db.get(m.Payment, first.matched_payment_id).unit_id == unit.id
    assert second.match_status == m.BankMatchStatus.UNMATCHED
