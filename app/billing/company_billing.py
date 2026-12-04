"""The company's own management fee to each building (plan 3.4, 4.7 step 6).

Price: fee_per_unit_agorot per unit per month INCLUDING VAT (default 39 NIS), and not
less than min_fee_agorot per building INCLUDING VAT (default 590 NIS). Both are kept on
the building row, as signed in the management agreement (section 4.1).

Free period (agreement section 4.2): no fee is charged up to and including
buildings.free_until. Months are not split: a calendar month whose first day is inside
the free period is free; every later month is charged in full.

On the 1st of each month a tax invoice for that month is issued through the
InvoiceProvider, stored in company_invoices, and entered in the building's books as an
approved expense (the agreement is the committee's standing approval), so it appears on
the next payment list. The committee pays it from the building's account; the company
never takes money on its own.

VAT (18%) is contained in the price and is shown separately on the invoice and in the
row: vat = gross * 18 / 118, rounded half up to the agora.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.base import InvoiceCustomer, InvoiceLine
from app.billing import common, notify
from app.billing.common import BillingError, ils
from app.billing.expenses import VAT_RATE_PCT, vat_part
from app.core.config import get_settings
from app.core.models import (
    Agreement,
    AgreementType,
    Building,
    CompanyInvoice,
    Expense,
    ExpenseStatus,
    Unit,
)
from app.core.timeutil import format_period, period_of, to_local


@dataclass
class FeeCalculation:
    period: str
    units: int
    per_unit_agorot: int
    minimum_agorot: int
    free: bool
    minimum_applied: bool
    gross_agorot: int            # what the building pays, including VAT
    vat_agorot: int

    @property
    def net_agorot(self) -> int:
        return self.gross_agorot - self.vat_agorot


def units_count(db: Session, building: Building) -> int:
    # package 9: a unit taken out of use (units.active = false) is not counted
    counted = db.scalar(select(func.count()).select_from(Unit).where(Unit.building_id == building.id,
                                                                     Unit.active.is_(True))) or 0
    return counted or (building.units_count or 0)


def is_free_period(building: Building, period: str) -> bool:
    return building.free_until is not None and common.period_start(period) <= building.free_until


def monthly_fee(db: Session, building: Building, period: str) -> FeeCalculation:
    """The management fee of one building for one month."""
    common.check_period(period)
    units = units_count(db, building)
    per_unit = building.fee_per_unit_agorot or 0
    minimum = building.min_fee_agorot or 0
    by_units = units * per_unit
    free = is_free_period(building, period)
    gross = 0 if free else max(by_units, minimum)
    return FeeCalculation(period=period, units=units, per_unit_agorot=per_unit, minimum_agorot=minimum, free=free,
                          minimum_applied=not free and minimum > by_units, gross_agorot=gross,
                          vat_agorot=vat_part(gross))


def is_billable(building: Building, period: str) -> bool:
    if building.status not in common.BILLABLE_STATUSES:
        return False
    return building.start_date is None or period_of(building.start_date) <= period


def issue_invoice(db: Session, building_id: int, period: str) -> CompanyInvoice | None:
    """Issue the tax invoice of one month (once). Returns None when nothing is charged
    (free period, building not active yet)."""
    building = common.get_building(db, building_id)
    existing = db.scalar(select(CompanyInvoice).where(CompanyInvoice.building_id == building_id,
                                                      CompanyInvoice.period == period))
    if existing is not None:
        return existing
    if not is_billable(building, period):
        return None
    fee = monthly_fee(db, building, period)
    if fee.gross_agorot <= 0:
        return None
    month = format_period(period)
    if fee.minimum_applied:
        lines = [InvoiceLine(description=f"דמי ניהול לחודש {month} (מחיר מינימום לבניין)", quantity=1,
                             unit_price_agorot=fee.gross_agorot, vat_rate_pct=float(VAT_RATE_PCT))]
    else:
        lines = [InvoiceLine(description=f"דמי ניהול לחודש {month}, לפי דירה", quantity=fee.units,
                             unit_price_agorot=fee.per_unit_agorot, vat_rate_pct=float(VAT_RATE_PCT))]
    customer = InvoiceCustomer(name=f"נציגות הבית המשותף {building.name}", address=f"{building.address}, {building.city}")
    issued = factory.get_invoices().issue_tax_invoice(customer, lines)
    if issued.total_agorot != fee.gross_agorot:
        raise BillingError(f"the invoice provider returned {issued.total_agorot} agorot, expected {fee.gross_agorot}")
    invoice = CompanyInvoice(building_id=building_id, period=period, amount_agorot=fee.gross_agorot,
                             vat_agorot=fee.vat_agorot, provider_doc_id=issued.provider_doc_id, pdf_path=issued.pdf_path)
    db.add(invoice)
    signer = db.scalar(select(Agreement.signed_by_person_id).where(
        Agreement.building_id == building_id, Agreement.type == AgreementType.MANAGEMENT)
        .order_by(Agreement.id.desc()).limit(1))
    db.add(Expense(building_id=building_id, category=common.MANAGEMENT_FEE_CATEGORY, amount_agorot=fee.gross_agorot,
                   vat_included=True, invoice_number=issued.provider_doc_id, invoice_file_path=issued.pdf_path,
                   invoice_date=common.period_start(period), status=ExpenseStatus.APPROVED,
                   approved_by_person_id=signer))
    db.flush()
    text = (f"שלום, מצורפת חשבונית מס על דמי הניהול לחודש {month}: {ils(fee.gross_agorot)} ₪ כולל מע\"מ "
            f"(מזה מע\"מ {ils(fee.vat_agorot)} ₪).\n"
            f"החשבונית נכנסה לרשימת התשלומים של הבניין. נבקש לשלם אותה מחשבון הבניין עד ה-10 בחודש.\n"
            f"{get_settings().BRAND_NAME}")
    notify.send_committee(db, building_id, notify.T_COMMITTEE_INVOICE, text,
                          {"period": period, "amount": ils(fee.gross_agorot), "vat": ils(fee.vat_agorot)},
                          file_path=issued.pdf_path)
    return invoice


def issue_monthly_invoices(db: Session, now: datetime) -> list[CompanyInvoice]:
    """Body of the `company_invoices` job (1st of the month): one invoice per building."""
    period = period_of(to_local(now).date())
    issued = []
    for building in common.billable_buildings(db):
        invoice = issue_invoice(db, building.id, period)
        if invoice is not None:
            issued.append(invoice)
    return issued
