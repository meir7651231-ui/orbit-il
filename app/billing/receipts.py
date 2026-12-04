"""Receipts: one numbered PDF receipt for every payment, in the name of the building's
committee (section 16(a) of the standard bylaws: "a receipt for every income").

Numbers run per building from 1 with no gaps. The number is taken inside the payment's
transaction: the building row is locked (SELECT ... FOR NO KEY UPDATE on PostgreSQL; on SQLite
the transaction must have started with app.core.db.begin_immediate), the last number is
read and the next one written. The unique constraint (building_id, number) is the
safety net. If the transaction rolls back, the number is not consumed.

The PDF is written once and never edited. The receipt is not a tax invoice.
"""
from __future__ import annotations

from html import escape

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, notify
from app.billing.common import BillingError, ils
from app.core import documents, files
from app.core.config import get_settings
from app.core.models import Building, Charge, Payment, PaymentAllocation, Person, Receipt, Unit
from app.core.timeutil import format_date, format_period, utcnow


def receipt_key(building_id: int, number: int) -> str:
    return f"buildings/{building_id}/receipts/receipt-{number:06d}.pdf"


def next_number(db: Session, building_id: int) -> int:
    """Lock the building's receipt book and return the next number."""
    # FOR NO KEY UPDATE, not FOR UPDATE: the payment row inserted earlier in this transaction
    # already holds FOR KEY SHARE on the building (its foreign key). Two payments of one
    # building asking for FOR UPDATE on top of that deadlock on PostgreSQL (found in package 8).
    locked = db.scalar(select(Building.id).where(Building.id == building_id).with_for_update(key_share=True))
    if locked is None:
        raise BillingError(f"building {building_id} not found")
    last = db.scalar(select(func.max(Receipt.number)).where(Receipt.building_id == building_id)) or 0
    return last + 1


def _allocation_lines(db: Session, payment: Payment) -> list[list[str]]:
    rows = db.execute(
        select(PaymentAllocation, Charge).outerjoin(Charge, Charge.id == PaymentAllocation.charge_id)
        .where(PaymentAllocation.payment_id == payment.id).order_by(PaymentAllocation.id)).all()
    lines = []
    for allocation, charge in rows:
        if charge is None:
            lines.append(["יתרת זכות לחיובים הבאים", "", ils(allocation.amount_agorot)])
        else:
            period = format_period(charge.period) if common.PERIOD_RE.match(charge.period or "") else charge.period
            lines.append([charge.description or common.CHARGE_TYPE_HE.get(charge.type.value, ""), period,
                          ils(allocation.amount_agorot)])
    return lines


def render_receipt_pdf(db: Session, receipt: Receipt) -> bytes:
    payment = db.get(Payment, receipt.payment_id)
    building = db.get(Building, receipt.building_id)
    unit = db.get(Unit, payment.unit_id) if payment.unit_id else None
    payer = db.get(Person, payment.payer_person_id) if payment.payer_person_id else None
    brand = escape(get_settings().BRAND_NAME)
    reference = payment.provider_payment_id or ""
    body = f"""
    <h1>קבלה מספר {receipt.number}</h1>
    <p>תאריך התשלום: {format_date(payment.received_at)}</p>
    <div class="doc-parties">
      <div class="doc-party"><p><strong>נציגות הבית המשותף {escape(building.name)}</strong><br>{escape(building.address)}, {escape(building.city)}</p></div>
      <div class="doc-party"><p>התקבל מאת: {escape(payer.full_name) if payer else ''}<br>
      עבור דירה {escape(unit.number) if unit else ''}, {escape(building.address)}</p></div>
    </div>
    {common.html_table(["עבור", "חודש", "סכום (₪)"], _allocation_lines(db, payment))}
    <div class="doc-amount"><p><strong>סך הכול התקבל: {ils(payment.amount_agorot)} ₪</strong></p></div>
    <p>אמצעי התשלום: {escape(common.METHOD_HE.get(payment.method.value, payment.method.value))}
    {('<br>אסמכתה: ' + escape(reference)) if reference else ''}</p>
    <p class="doc-note">הקבלה הופקה בשם הנציגות בידי {brand}, נותנת שירותי הניהול לבניין. המסמך אינו חשבונית מס.</p>
    """
    return documents.html_to_pdf(body, title=f"קבלה מספר {receipt.number}")


def issue_receipt(db: Session, payment: Payment) -> Receipt:
    """Give the payment its receipt (once). Call after the payment was allocated, so the
    receipt can say what it paid for."""
    if payment.receipt_id is not None:
        return db.get(Receipt, payment.receipt_id)
    if payment.amount_agorot <= 0:
        raise BillingError("only money that came in gets a receipt")
    number = next_number(db, payment.building_id)
    receipt = Receipt(building_id=payment.building_id, number=number, payment_id=payment.id)
    db.add(receipt)
    db.flush()
    payment.receipt_id = receipt.id
    receipt.file_path = files.get_storage().save(receipt_key(payment.building_id, number),
                                                 render_receipt_pdf(db, receipt))
    db.flush()
    return receipt


def ensure_pdf(db: Session, receipt: Receipt) -> str:
    """Storage key of the receipt PDF; renders it when the row has no file yet (rows that
    were loaded from another system or by the demo seed)."""
    storage = files.get_storage()
    if receipt.file_path and storage.exists(receipt.file_path):
        return receipt.file_path
    receipt.file_path = storage.save(receipt_key(receipt.building_id, receipt.number), render_receipt_pdf(db, receipt))
    db.flush()
    return receipt.file_path


def send_receipt(db: Session, receipt: Receipt, *, proactive: bool = True, to_person_id: int | None = None):
    """Send the receipt PDF on WhatsApp to the payer (or to another person of the unit).
    Returns the outbox row, or None when there is nobody with a phone."""
    payment = db.get(Payment, receipt.payment_id)
    person = db.get(Person, to_person_id or payment.payer_person_id) if (to_person_id or payment.payer_person_id) else None
    if person is None or not person.phone_e164:
        return None
    unit = db.get(Unit, payment.unit_id)
    caption = (f"שלום {person.full_name}, התקבל תשלום בסך {ils(payment.amount_agorot)} ₪ עבור דירה {unit.number}. "
               f"מצורפת קבלה מספר {receipt.number}. תודה!\n{notify.signature()}")
    row = notify.send_file(db, person, ensure_pdf(db, receipt), caption, building_id=receipt.building_id,
                           proactive=proactive)
    if receipt.sent_at is None:
        receipt.sent_at = utcnow()
    return row


def list_receipts(db: Session, unit_id: int, *, limit: int = 12, payer_person_id: int | None = None) -> list[tuple[Receipt, Payment]]:
    """Latest receipts of a unit, newest first (optionally only payments made by one person)."""
    stmt = (select(Receipt, Payment).join(Payment, Payment.id == Receipt.payment_id)
            .where(Payment.unit_id == unit_id).order_by(Receipt.number.desc()).limit(limit))
    if payer_person_id is not None:
        stmt = stmt.where(Payment.payer_person_id == payer_person_id)
    return [(r, p) for r, p in db.execute(stmt).all()]


def numbering_gaps(db: Session, building_id: int) -> list[int]:
    """Receipt numbers missing from 1..max (must always be empty)."""
    numbers = set(db.scalars(select(Receipt.number).where(Receipt.building_id == building_id)))
    return [n for n in range(1, (max(numbers) if numbers else 0) + 1) if n not in numbers]
