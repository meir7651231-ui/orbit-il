"""Criterion 10: first month free, a 12-unit building pays the 590 NIS minimum, VAT is
computed and shown separately."""
from __future__ import annotations

import io
from datetime import date, datetime

from pypdf import PdfReader
from sqlalchemy import func, select

from app.billing import bank_import, common, company_billing, expenses
from app.billing.expenses import vat_part
from app.core import files, scheduler, timeutil
from app.core import models as m
from tests.billing.conftest import chair_of, local, make_billing_building, outbox_texts
from tests.conftest import fresh


def building(db, units: int, **kwargs) -> m.Building:
    kwargs.setdefault("start", date(2027, 1, 1))
    kwargs.setdefault("free_until", date(2027, 1, 31))
    return make_billing_building(db, units=units, **kwargs)


def test_first_month_is_free(db):
    bld = building(db, 24)
    fee = company_billing.monthly_fee(db, bld, "2027-01")
    assert fee.free and (fee.gross_agorot, fee.vat_agorot, fee.net_agorot) == (0, 0, 0)
    assert company_billing.issue_invoice(db, bld.id, "2027-01") is None
    assert db.scalar(select(func.count()).select_from(m.CompanyInvoice)) == 0
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 0
    assert not company_billing.monthly_fee(db, bld, "2027-02").free


def test_twelve_units_pay_the_minimum_with_vat_shown_separately(db):
    bld = building(db, 12)
    fee = company_billing.monthly_fee(db, bld, "2027-02")
    assert fee.minimum_applied and fee.units == 12
    assert fee.gross_agorot == 59_000                       # 590.00 NIS including VAT, not 12 x 39 = 468
    assert fee.vat_agorot == 9_000 and fee.net_agorot == 50_000          # 590 * 18 / 118 = 90.00
    invoice = company_billing.issue_invoice(db, bld.id, "2027-02")
    assert (invoice.amount_agorot, invoice.vat_agorot, invoice.period) == (59_000, 9_000, "2027-02")
    assert invoice.provider_doc_id.startswith("mockinv_")
    text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(files.get_storage().read(invoice.pdf_path))).pages)
    assert "590.00" in text and "90.00" in text and "500.00" in text      # total, VAT, before VAT: three separate figures


def test_twenty_four_units_pay_per_unit(db):
    bld = building(db, 24)
    fee = company_billing.monthly_fee(db, bld, "2027-02")
    assert not fee.minimum_applied and fee.gross_agorot == 24 * 3_900 == 93_600
    assert fee.vat_agorot == 14_278 and fee.net_agorot == 79_322          # 936 * 18 / 118 = 142.779... -> 142.78
    assert fee.net_agorot + fee.vat_agorot == fee.gross_agorot
    assert company_billing.issue_invoice(db, bld.id, "2027-02").vat_agorot == 14_278


def test_fifteen_and_sixteen_units_around_the_minimum(db):
    assert company_billing.monthly_fee(db, building(db, 15, name="א"), "2027-02").gross_agorot == 59_000    # 585 < 590
    sixteen = company_billing.monthly_fee(db, building(db, 16, name="ב"), "2027-02")
    assert sixteen.gross_agorot == 62_400 and not sixteen.minimum_applied


def test_vat_rounding_is_integer_half_up():
    assert vat_part(59_000) == 9_000 and vat_part(93_600) == 14_278 and vat_part(0) == 0
    assert vat_part(118) == 18 and vat_part(59) == 9 and vat_part(3_900) == 595     # 594.91... -> 595
    for gross in range(0, 3_000, 7):
        vat = vat_part(gross)
        assert isinstance(vat, int) and abs(vat * 118 - gross * 18) <= 59             # within half an agora


def test_invoice_is_issued_once_and_becomes_an_approved_expense(db):
    bld = building(db, 12)
    first = company_billing.issue_invoice(db, bld.id, "2027-02")
    again = company_billing.issue_invoice(db, bld.id, "2027-02")
    assert again.id == first.id and db.scalar(select(func.count()).select_from(m.CompanyInvoice)) == 1
    expense = db.scalars(select(m.Expense)).one()
    assert (expense.category, expense.amount_agorot, expense.status) == (common.MANAGEMENT_FEE_CATEGORY, 59_000, m.ExpenseStatus.APPROVED)
    assert expense.invoice_number == first.provider_doc_id and expense.invoice_file_path == first.pdf_path
    chair = chair_of(db, bld)
    assert any("590.00 ₪ כולל מע\"מ" in t and "90.00" in t for t in outbox_texts(db, chair.phone_e164))
    # the committee pays it from the building's account: the invoice is marked paid
    batch = expenses.create_payment_batch(db, bld.id)
    assert batch.total_agorot == 59_000
    timeutil.set_clock(lambda: local(2027, 2, 9, 9))
    data = "תאריך,תיאור,סכום\n08/02/2027,העברה לחברת הניהול,-590.00\n".encode()
    bank_import.import_statement(db, bld.id, data, "feb.csv")
    assert expense.status == m.ExpenseStatus.PAID and first.paid_at is not None


def test_not_billed_before_start_or_when_not_active(db):
    future = building(db, 24, start=date(2027, 3, 1), free_until=date(2027, 3, 31))
    assert company_billing.issue_invoice(db, future.id, "2027-02") is None
    closed = building(db, 24, name="סגור")
    closed.status = m.BuildingStatus.CLOSED
    assert company_billing.issue_invoice(db, closed.id, "2027-02") is None
    lead = building(db, 24, name="ליד")
    lead.status = m.BuildingStatus.ONBOARDING
    assert company_billing.issue_invoice(db, lead.id, "2027-02") is None


def test_monthly_job_bills_every_active_building_once(db):
    small, large, free = building(db, 12, name="קטן"), building(db, 30, name="גדול"), building(
        db, 20, name="חדש", start=date(2027, 2, 1), free_until=date(2027, 2, 28))
    db.commit()
    with timeutil.frozen_time(datetime(2027, 2, 1, 8, 30)):
        assert scheduler.run_scheduled("company_invoices", timeutil.utcnow()) is True
        assert scheduler.run_scheduled("company_invoices", timeutil.utcnow()) is False
    fresh(db)
    invoices = {i.building_id: i for i in db.scalars(select(m.CompanyInvoice))}
    assert set(invoices) == {small.id, large.id} and free.id not in invoices
    assert invoices[small.id].amount_agorot == 59_000 and invoices[large.id].amount_agorot == 117_000
    assert invoices[large.id].vat_agorot == vat_part(117_000) == 17_847
    assert {i.period for i in invoices.values()} == {"2027-02"}
