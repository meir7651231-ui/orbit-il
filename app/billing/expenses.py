"""Expenses and payment lists (plan 4.4 step 10, 2.4).

The company never moves money. An expense is recorded with its invoice, a committee
member approves it, the system gathers approved expenses into a payment list
(`payment_batches`) and a bank signatory of the committee makes the transfers from the
building's account and marks the list as executed (or the bank-statement matching marks
each expense as paid).

Status flow: pending_approval -> approved -> in_payment_batch -> paid.
An expense without an invoice (number or file) never enters a payment list (plan,
obstacle 9; section 16(a) of the standard bylaws: a voucher for every expense).
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common, notify
from app.billing.common import BillingError, ils
from app.core.models import (
    CommitteeMember,
    CompanyInvoice,
    Expense,
    ExpenseStatus,
    Payment,
    PaymentBatch,
    PaymentBatchStatus,
    Ticket,
    Vendor,
)
from app.core.timeutil import ensure_utc, to_local, utcnow

VAT_RATE_PCT = 18


def vat_part(gross_agorot: int, rate_pct: int = VAT_RATE_PCT) -> int:
    """The VAT contained in an amount that includes VAT (rounded half up)."""
    return common.div_half_up(gross_agorot * rate_pct, 100 + rate_pct)


def record_expense(db: Session, building_id: int, *, category: str, amount_agorot: int,
                   vendor_id: int | None = None, ticket_id: int | None = None, invoice_number: str | None = None,
                   invoice_file_path: str | None = None, invoice_date: date | None = None,
                   vat_included: bool = True) -> Expense:
    """Record an expense that waits for a committee member's approval."""
    common.get_building(db, building_id)
    if not (category or "").strip():
        raise BillingError("an expense needs a category")
    if not isinstance(amount_agorot, int) or isinstance(amount_agorot, bool) or amount_agorot <= 0:
        raise BillingError("amount_agorot must be a positive integer")
    if vendor_id is not None and db.get(Vendor, vendor_id) is None:
        raise BillingError(f"vendor {vendor_id} not found")
    if ticket_id is not None:
        ticket = db.get(Ticket, ticket_id)
        if ticket is None or ticket.building_id != building_id:
            raise BillingError("the ticket does not belong to this building")
    expense = Expense(building_id=building_id, vendor_id=vendor_id, ticket_id=ticket_id, category=category.strip()[:60],
                      amount_agorot=amount_agorot, vat_included=vat_included, invoice_number=invoice_number,
                      invoice_file_path=invoice_file_path, invoice_date=invoice_date,
                      status=ExpenseStatus.PENDING_APPROVAL)
    db.add(expense)
    db.flush()
    return expense


def approve_expense(db: Session, expense_id: int, approved_by_person_id: int) -> Expense:
    """Approval by a committee member of the same building who may approve."""
    expense = _get(db, expense_id)
    if not common.is_committee_approver(db, expense.building_id, approved_by_person_id):
        raise BillingError("only a committee member of this building who may approve can approve an expense")
    if expense.status != ExpenseStatus.PENDING_APPROVAL:
        return expense
    expense.status = ExpenseStatus.APPROVED
    expense.approved_by_person_id = approved_by_person_id
    db.flush()
    return expense


def has_invoice(expense: Expense) -> bool:
    return bool((expense.invoice_number or "").strip() or (expense.invoice_file_path or "").strip())


def create_payment_batch(db: Session, building_id: int, *, notify_committee: bool = True) -> PaymentBatch | None:
    """Gather every approved expense that has an invoice into one payment list and send
    it to the committee's bank signatories. None when there is nothing to pay."""
    common.get_building(db, building_id)
    ready = [e for e in db.scalars(select(Expense).where(
        Expense.building_id == building_id, Expense.status == ExpenseStatus.APPROVED).order_by(Expense.id))
        if has_invoice(e)]
    if not ready:
        return None
    items = []
    for expense in ready:
        vendor = db.get(Vendor, expense.vendor_id) if expense.vendor_id else None
        items.append({"expense_id": expense.id, "vendor_id": expense.vendor_id, "vendor": vendor.name if vendor else None,
                      "category": expense.category, "amount_agorot": expense.amount_agorot,
                      "invoice_number": expense.invoice_number})
        expense.status = ExpenseStatus.IN_PAYMENT_BATCH
    batch = PaymentBatch(building_id=building_id, total_agorot=sum(e.amount_agorot for e in ready),
                         status=PaymentBatchStatus.SENT_TO_COMMITTEE, items_json=items)
    db.add(batch)
    db.flush()
    if notify_committee:
        lines = [f"- {item['vendor'] or item['category']}: {ils(item['amount_agorot'])} ₪"
                 + (f" (חשבונית {item['invoice_number']})" if item["invoice_number"] else "") for item in items]
        text = ("שלום, רשימת התשלומים לספקים מחשבון הבניין מוכנה:\n" + "\n".join(lines)
                + f"\nסך הכול: {ils(batch.total_agorot)} ₪.\n"
                "נבקש לבצע את ההעברות מחשבון הבניין ולסמן \"שולם\" בלוח הבקרה.\n" + notify.signature())
        people = common.committee_people(db, building_id, signatories=True) or common.committee_people(db, building_id, approvers=True)
        for person in people:
            notify.send(db, person, notify.T_COMMITTEE_BATCH, text,
                        {"batch_id": batch.id, "total": ils(batch.total_agorot), "batch_total": ils(batch.total_agorot),
                         "items": len(items)},
                        building_id=building_id)
    return batch


def mark_expense_paid(db: Session, expense_id: int, paid_at: datetime | None = None) -> Expense:
    expense = _get(db, expense_id)
    if expense.status == ExpenseStatus.PENDING_APPROVAL:
        raise BillingError("an expense must be approved before it is paid")
    if expense.status != ExpenseStatus.PAID:
        expense.status = ExpenseStatus.PAID
        expense.paid_at = ensure_utc(paid_at) if paid_at else utcnow()
        _mark_company_invoice_paid(db, expense)
        db.flush()
    return expense


def mark_batch_executed(db: Session, batch_id: int, executed_by_person_id: int) -> PaymentBatch:
    """A bank signatory of the committee confirms that the transfers were made."""
    batch = db.get(PaymentBatch, batch_id)
    if batch is None:
        raise BillingError(f"payment batch {batch_id} not found")
    signatory = db.scalar(select(CommitteeMember.id).where(
        CommitteeMember.building_id == batch.building_id, CommitteeMember.person_id == executed_by_person_id,
        CommitteeMember.is_bank_signatory.is_(True)))
    if signatory is None:
        raise BillingError("only a bank signatory of this building's committee can mark a payment list as executed")
    if batch.status == PaymentBatchStatus.EXECUTED:
        return batch
    now = utcnow()
    for item in batch.items_json or []:
        expense = db.get(Expense, item["expense_id"])
        if expense is not None and expense.building_id == batch.building_id and expense.status != ExpenseStatus.PAID:
            mark_expense_paid(db, expense.id, now)
    batch.status = PaymentBatchStatus.EXECUTED
    batch.executed_by_person_id = executed_by_person_id
    db.flush()
    return batch


def _mark_company_invoice_paid(db: Session, expense: Expense) -> None:
    """When the building pays our management-fee invoice, note it on the invoice row."""
    if expense.category != common.MANAGEMENT_FEE_CATEGORY or not expense.invoice_number:
        return
    for invoice in db.scalars(select(CompanyInvoice).where(
            CompanyInvoice.building_id == expense.building_id, CompanyInvoice.paid_at.is_(None))):
        if invoice.provider_doc_id and invoice.provider_doc_id == expense.invoice_number:
            invoice.paid_at = expense.paid_at


def record_clearing_fee(db: Session, payment: Payment) -> Expense | None:
    """Book the clearing company's fee on a card/Bit payment as a paid expense of the
    building (category "עמלות סליקה"). The fee never reaches the bank account: the
    clearing company pays out the net amount, so the expense is paid the moment the
    payment is made. One expense row per payment; idempotent."""
    if not payment.fee_agorot or payment.fee_agorot <= 0:
        return None
    reference = f"fee:{payment.id}"
    existing = db.scalar(select(Expense).where(
        Expense.building_id == payment.building_id, Expense.category == common.CLEARING_FEE_CATEGORY,
        Expense.invoice_number == reference))
    if existing is not None:
        return existing
    expense = Expense(building_id=payment.building_id, category=common.CLEARING_FEE_CATEGORY,
                      amount_agorot=payment.fee_agorot, vat_included=True, invoice_number=reference,
                      invoice_date=to_local(payment.received_at).date(), status=ExpenseStatus.PAID,
                      paid_at=payment.received_at)
    db.add(expense)
    db.flush()
    return expense


def _get(db: Session, expense_id: int) -> Expense:
    expense = db.get(Expense, expense_id)
    if expense is None:
        raise BillingError(f"expense {expense_id} not found")
    return expense


def pending_approval(db: Session, building_id: int) -> list[Expense]:
    return list(db.scalars(select(Expense).where(
        Expense.building_id == building_id, Expense.status == ExpenseStatus.PENDING_APPROVAL).order_by(Expense.id)))

