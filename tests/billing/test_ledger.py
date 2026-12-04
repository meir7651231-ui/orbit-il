"""Criterion 7: opening balance + income - expenses = computed bank balance, in every
scenario; plus the ledger, the unit statement and the collection status."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.billing import bank_import, charges, expenses, ledger, payments
from app.core import models as m
from app.core import timeutil
from tests.billing.conftest import FEE, chair_of, local, make_vendors, units_of


def statement_csv(opening: int, lines: list[tuple[str, str, int]]) -> bytes:
    """A small bank statement: (dd/mm/yyyy, description, signed agorot) with a running balance."""
    out = ["תאריך,תיאור,סכום,יתרה"]
    balance = opening
    for day, text, amount in lines:
        balance += amount
        out.append(f"{day},{text},{amount / 100:.2f},{balance / 100:.2f}")
    return ("\n".join(out) + "\n").encode()


def paid_expense(db, bld, vendor, amount, invoice, paid_on=None):
    expense = expenses.record_expense(db, bld.id, category="ניקיון", amount_agorot=amount, vendor_id=vendor.id,
                                      invoice_number=invoice, invoice_date=date(2027, 1, 2))
    expenses.approve_expense(db, expense.id, chair_of(db, bld).id)
    if paid_on is not None:
        expenses.mark_expense_paid(db, expense.id, paid_on)
    return expense


@pytest.fixture
def month(db, bld):
    timeutil.set_clock(lambda: local(2027, 1, 20, 9))
    charges.create_monthly_charges(db, bld.id, "2027-01")
    return bld


def test_fully_reconciled_books_equal_the_bank_balance_exactly(db, month):
    """Everything went through the bank: opening + income - expenses == bank balance."""
    bld = month
    vendor = make_vendors(db)["cleaning"]
    paid_expense(db, bld, vendor, 180_000, "INV-1")
    lines = [(f"0{3 + i}/01/2027", f"העברה דירה {i + 1}", FEE) for i in range(6)]
    lines.append(("09/01/2027", "העברה למבריק שירותי ניקיון", -180_000))
    result = bank_import.import_statement(db, bld.id, statement_csv(500_000, lines), "jan.csv")
    assert result.match.unmatched == []
    rec = ledger.reconcile(db, bld.id)
    assert (rec.opening_agorot, rec.income_agorot, rec.expenses_agorot) == (500_000, 6 * FEE, 180_000)
    assert rec.ledger_balance_agorot == 500_000 + 6 * FEE - 180_000 == rec.bank_balance_agorot
    assert rec.statement_balance_agorot == rec.bank_balance_agorot
    assert rec.fully_reconciled and rec.balanced and rec.difference_agorot == 0


def test_open_items_explain_every_agora_between_books_and_bank(db, month):
    """Card payments in transit, a reported cheque, an expense paid but not yet in the
    bank, and an unidentified deposit: the identity still closes to zero."""
    bld = month
    units = units_of(db, bld)
    vendor = make_vendors(db)["cleaning"]
    for index, fee in ((0, 610), (1, 715)):                                 # card + Bit, not paid out yet
        payments.record_payment(db, building_id=bld.id, unit_id=units[index].id, amount_agorot=FEE, method="card",
                                source="webhook", fee_agorot=fee, provider_payment_id=f"c{index}",
                                received_at=local(2027, 1, 5), send_receipt=False)
    payments.record_payment(db, building_id=bld.id, unit_id=units[2].id, amount_agorot=FEE, method="cheque",
                            source="manual", received_at=local(2027, 1, 6), send_receipt=False)
    paid_expense(db, bld, vendor, 180_000, "INV-1", paid_on=local(2027, 1, 8))
    lines = [("04/01/2027", "העברה דירה 4", FEE), ("07/01/2027", "הפקדה לא מזוהה", 12_345)]
    bank_import.import_statement(db, bld.id, statement_csv(500_000, lines), "jan.csv")
    rec = ledger.reconcile(db, bld.id)
    assert rec.income_agorot == 4 * FEE and rec.expenses_agorot == 180_000 + 610 + 715
    assert rec.in_transit_agorot == 2 * FEE - 610 - 715
    assert rec.undeposited_agorot == FEE
    assert rec.expenses_not_in_bank_agorot == 180_000
    assert (rec.unmatched_bank_agorot, rec.unmatched_bank_lines) == (12_345, 1)
    assert rec.bank_balance_agorot == 500_000 + FEE + 12_345
    assert rec.ledger_balance_agorot - rec.explained_agorot == rec.bank_balance_agorot
    assert rec.difference_agorot == 0 and rec.balanced and not rec.fully_reconciled

    # the clearing company pays out, the cheque is deposited, the vendor transfer shows up
    more = [("10/01/2027", "זיכוי סליקה משולם", 2 * FEE - 610 - 715), ("11/01/2027", "הפקדת שיק", FEE),
            ("12/01/2027", "העברה למבריק שירותי ניקיון", -180_000)]
    bank_import.import_statement(db, bld.id, statement_csv(500_000 + FEE + 12_345, more), "jan2.csv")
    rec = ledger.reconcile(db, bld.id)
    assert (rec.in_transit_agorot, rec.undeposited_agorot, rec.expenses_not_in_bank_agorot) == (0, 0, 0)
    assert rec.difference_agorot == 0 and rec.balanced
    assert rec.ledger_balance_agorot + 12_345 == rec.bank_balance_agorot    # only the unidentified deposit is left
    assert rec.statement_gap_agorot == 0


def test_reconciliation_as_of_an_earlier_date(db, month):
    bld = month
    units = units_of(db, bld)
    payments.record_payment(db, building_id=bld.id, unit_id=units[0].id, amount_agorot=FEE, method="card",
                            source="webhook", fee_agorot=610, provider_payment_id="c0", received_at=local(2027, 1, 5),
                            send_receipt=False)
    bank_import.import_statement(db, bld.id, statement_csv(100_000, [("03/01/2027", "העברה דירה 2", FEE),
                                                                    ("10/01/2027", "זיכוי סליקה", FEE - 610)]), "j.csv")
    before = ledger.reconcile(db, bld.id, date(2027, 1, 9))
    assert before.in_transit_agorot == FEE - 610 and before.balanced
    assert before.bank_balance_agorot == 100_000 + FEE
    after = ledger.reconcile(db, bld.id, date(2027, 1, 10))
    assert after.in_transit_agorot == 0 and after.fully_reconciled


def test_reversal_refund_and_cancellation_keep_the_books_balanced(db, month):
    bld = month
    units = units_of(db, bld)
    cheque = payments.record_payment(db, building_id=bld.id, unit_id=units[0].id, amount_agorot=FEE, method="cheque",
                                     source="manual", send_receipt=False)
    payments.reverse_payment(db, cheque.id, "הצ'ק חזר")
    card = payments.record_payment(db, building_id=bld.id, unit_id=units[1].id, amount_agorot=FEE, method="card",
                                   source="webhook", fee_agorot=610, provider_payment_id="c1", send_receipt=False)
    payments.reverse_payment(db, card.id, "זיכוי")
    rec = ledger.reconcile(db, bld.id)
    assert rec.income_agorot == 0 and rec.expenses_agorot == 610            # the fee is not returned
    assert rec.in_transit_agorot == -610 and rec.undeposited_agorot == 0
    assert rec.difference_agorot == 0 and rec.balanced
    # the clearing company nets the fee from its next pay-out
    payments.record_payment(db, building_id=bld.id, unit_id=units[2].id, amount_agorot=FEE, method="card",
                            source="webhook", fee_agorot=610, provider_payment_id="c2", send_receipt=False)
    bank_import.import_statement(db, bld.id, statement_csv(0, [("20/01/2027", "זיכוי סליקה", FEE - 610 - 610)]), "s.csv")
    rec = ledger.reconcile(db, bld.id)
    assert rec.fully_reconciled and rec.bank_balance_agorot == FEE - 1_220


def test_a_bank_line_changed_behind_the_books_is_detected(db, month):
    """The check is real: break a matched amount and the difference is no longer zero."""
    bld = month
    bank_import.import_statement(db, bld.id, statement_csv(0, [("03/01/2027", "העברה דירה 2", FEE)]), "j.csv")
    assert ledger.reconcile(db, bld.id).balanced
    payment = db.scalars(select(m.Payment)).one()
    payment.amount_agorot += 100                                             # books say 351, the bank says 350
    db.flush()
    rec = ledger.reconcile(db, bld.id)
    assert rec.difference_agorot == 100 and not rec.balanced


def test_missing_statement_lines_show_as_a_statement_gap(db, month):
    bld = month
    data = "תאריך,תיאור,סכום,יתרה\n03/01/2027,העברה דירה 2,350.00,1350.00\n09/01/2027,העברה דירה 3,350.00,2700.00\n".encode()
    bank_import.import_statement(db, bld.id, data, "gap.csv")                 # 1,000 NIS of lines are missing in between
    rec = ledger.reconcile(db, bld.id)
    assert rec.opening_agorot == 100_000 and rec.statement_gap_agorot == -100_000 and not rec.balanced
    assert rec.difference_agorot == 0
    check = ledger.month_close_check(db, bld.id, "2027-01")
    assert check["ok"] is False and check["statement_complete"] is False


def test_month_close_check(db, month):
    bld = month
    lines = [("03/01/2027", "העברה דירה 2", FEE), ("31/01/2027", "הפקדה לא מזוהה", 5_000)]
    bank_import.import_statement(db, bld.id, statement_csv(0, lines), "j.csv")
    check = ledger.month_close_check(db, bld.id, "2027-01")
    assert check["ok"] is False and len(check["unmatched_transaction_ids"]) == 1 and check["statement_complete"]
    bank_import.ignore_transaction(db, bld.id, check["unmatched_transaction_ids"][0], "הפקדה של הבנק")
    assert ledger.month_close_check(db, bld.id, "2027-01")["ok"] is True


def test_ledger_lists_every_income_with_a_receipt_and_every_expense_with_a_voucher(db, month):
    """Section 16(a) of the standard bylaws."""
    bld = month
    units = units_of(db, bld)
    vendor = make_vendors(db)["cleaning"]
    payments.record_payment(db, building_id=bld.id, unit_id=units[0].id, amount_agorot=FEE, method="card", source="webhook",
                            fee_agorot=610, provider_payment_id="c0", received_at=local(2027, 1, 5), send_receipt=False)
    payments.record_payment(db, building_id=bld.id, unit_id=units[1].id, amount_agorot=FEE + 5_000, method="bank_transfer",
                            source="manual", received_at=local(2027, 1, 7), send_receipt=False)
    paid_expense(db, bld, vendor, 180_000, "INV-1", paid_on=local(2027, 1, 8))
    paid_expense(db, bld, vendor, 99_900, "INV-2")                           # approved, not paid: not in the ledger yet
    entries = ledger.ledger_entries(db, bld.id, date(2027, 1, 1), date(2027, 1, 31))
    assert [(e.kind, e.amount_agorot, e.reference) for e in entries] == [
        ("income", FEE, "קבלה 1"), ("expense", 610, "fee:1"), ("income", FEE + 5_000, "קבלה 2"), ("expense", 180_000, "INV-1")]
    assert all(e.reference for e in entries)
    totals = ledger.ledger_totals(db, bld.id, date(2027, 1, 1), date(2027, 1, 31))
    assert (totals.income_agorot, totals.expenses_agorot, totals.net_agorot) == (2 * FEE + 5_000, 180_610, 2 * FEE + 5_000 - 180_610)
    assert totals.income_by_type == {"monthly": 2 * FEE, "credit": 5_000}
    assert totals.expenses_by_category == {"ניקיון": 180_000, "עמלות סליקה": 610}
    assert ledger.ledger_entries(db, bld.id, date(2027, 2, 1), date(2027, 2, 28)) == []
    rows = list(csv.reader(io.StringIO(ledger.ledger_csv(db, bld.id).decode("utf-8-sig"))))
    assert rows[0] == ledger.LEDGER_HEADERS and len(rows) == 5 and rows[1][5] == "350.00"
    assert ledger.ledger_pdf(db, bld.id, date(2027, 1, 1), date(2027, 1, 31))[:5] == b"%PDF-"


def test_unit_statement_running_balance(db, bld):
    with timeutil.frozen_time(datetime(2027, 2, 20, 9, 0)):
        for period in ("2026-12", "2027-01", "2027-02"):
            charges.create_monthly_charges(db, bld.id, period)
        unit = units_of(db, bld)[0]
        payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=50_000, method="bank_transfer",
                                source="manual", received_at=local(2026, 12, 15), send_receipt=False)
        cheque = payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=20_000, method="cheque",
                                         source="manual", received_at=local(2027, 1, 20), send_receipt=False)
        payments.reverse_payment(db, cheque.id, "חזר")
        statement = ledger.unit_statement(db, unit.id)
    assert [(line.kind, line.debit_agorot, line.credit_agorot, line.balance_agorot) for line in statement.lines] == [
        ("charge", FEE, 0, 35_000), ("payment", 0, 50_000, -15_000), ("charge", FEE, 0, 20_000),
        ("payment", 0, 20_000, 0), ("charge", FEE, 0, 35_000), ("reversal", 0, -20_000, 55_000)]
    assert statement.balance_agorot == 55_000 == payments.unit_balance(db, unit.id)
    assert (statement.charged_agorot, statement.paid_agorot) == (105_000, 50_000)
    rows = list(csv.reader(io.StringIO(ledger.unit_statement_csv(db, unit.id).decode("utf-8-sig"))))
    assert rows[0] == ledger.STATEMENT_HEADERS and rows[-1][-1] == "550.00" and rows[2][2] == "קבלה 1"
    assert ledger.unit_statement_pdf(db, unit.id)[:5] == b"%PDF-"


def test_collection_status_and_debt_totals(db, month):
    bld = month
    units = units_of(db, bld)
    for unit in units[:12]:
        payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE, method="bank_transfer",
                                source="manual", send_receipt=False)
    payments.record_payment(db, building_id=bld.id, unit_id=units[12].id, amount_agorot=FEE // 2, method="cheque",
                            source="manual", send_receipt=False)
    payments.record_payment(db, building_id=bld.id, unit_id=units[13].id, amount_agorot=2 * FEE, method="cheque",
                            source="manual", send_receipt=False)       # overpaid: its credit does not hide others' debt
    status = ledger.collection_status(db, bld.id, "2027-01")
    assert (status.charged_agorot, status.collected_agorot, status.open_agorot) == (24 * FEE, 13 * FEE + FEE // 2, 10 * FEE + FEE // 2)
    assert (status.units_paid, status.units_partial, status.units_open) == (13, 1, 10)
    assert status.rate_bp == (13 * FEE + FEE // 2) * 10_000 // (24 * FEE) and status.rate_text == "56.25%"
    assert status.total_debt_agorot == ledger.total_debt(db, bld.id) == 10 * FEE + FEE // 2 and status.units_in_debt == 11
    assert ledger.collection_status(db, bld.id, "2027-02").rate_text == "0.00%"
