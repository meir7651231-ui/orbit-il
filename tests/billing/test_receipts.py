"""Criterion 4: receipt numbers run per building with no gaps, also under 20 concurrent
payments; plus the receipt PDF and its delivery."""
from __future__ import annotations

import io
import threading

from pypdf import PdfReader
from sqlalchemy import func, select

from app.adapters import factory
from app.billing import charges, common, payments, receipts
from app.core import db as core_db
from app.core import files, webhooks
from app.core import models as m
from tests.billing.conftest import FEE, make_billing_building, units_of
from tests.conftest import fresh


def numbers(db, building_id: int) -> list[int]:
    return sorted(db.scalars(select(m.Receipt.number).where(m.Receipt.building_id == building_id)))


def run_threads(workers) -> list[BaseException]:
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(workers))

    def wrap(fn):
        def inner():
            try:
                barrier.wait(timeout=30)
                fn()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        return inner

    threads = [threading.Thread(target=wrap(fn)) for fn in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return errors


def test_numbers_are_sequential_per_building(db, bld):
    other = make_billing_building(db, units=3, name="הרימון 8")
    units_a, units_b = units_of(db, bld), units_of(db, other)
    for index in range(5):
        payments.record_payment(db, building_id=bld.id, unit_id=units_a[index].id, amount_agorot=FEE,
                                method="bank_transfer", source="manual")
        if index < 3:
            payments.record_payment(db, building_id=other.id, unit_id=units_b[index].id, amount_agorot=FEE,
                                    method="cheque", source="manual")
    assert numbers(db, bld.id) == [1, 2, 3, 4, 5]
    assert numbers(db, other.id) == [1, 2, 3]                  # each building has its own book
    assert receipts.numbering_gaps(db, bld.id) == [] and receipts.numbering_gaps(db, other.id) == []
    for payment in db.scalars(select(m.Payment)):
        assert payment.receipt_id is not None


def test_a_failed_transaction_does_not_consume_a_number(db, bld):
    unit = units_of(db, bld)[0]
    payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=100, method="cheque", source="manual")
    db.commit()
    payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=200, method="cheque", source="manual")
    db.rollback()                                               # number 2 was taken and given back
    payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=300, method="cheque", source="manual")
    db.commit()
    assert numbers(db, bld.id) == [1, 2]


def test_twenty_simultaneous_payments_get_twenty_consecutive_numbers(db, bld):
    """Criterion 4: 20 threads, each in its own transaction, record a payment at once."""
    unit_ids = [u.id for u in units_of(db, bld)][:20]
    building_id = bld.id
    db.commit()

    def worker(unit_id: int):
        def run():
            with core_db.session_scope(immediate=True) as session:
                payments.record_payment(session, building_id=building_id, unit_id=unit_id, amount_agorot=FEE,
                                        method="bank_transfer", source="manual")
        return run

    errors = run_threads([worker(unit_id) for unit_id in unit_ids])
    assert errors == []
    fresh(db)
    assert numbers(db, building_id) == list(range(1, 21))        # 1..20: no gap, no duplicate
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 20
    assert len({p.receipt_id for p in db.scalars(select(m.Payment))}) == 20
    for receipt in db.scalars(select(m.Receipt)):
        assert files.get_storage().exists(receipt.file_path)


def test_twenty_simultaneous_webhooks_get_twenty_consecutive_numbers(db, bld):
    """The same through the payments-webhook path (clearing fee and hook included),
    continuing after receipts that already exist."""
    units = units_of(db, bld)
    for unit in units[20:23]:
        payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE, method="cheque", source="manual")
    db.commit()
    building_id = bld.id
    payloads = [{"provider_payment_id": f"conc_{u.id}", "unit_ref": f"{building_id}:{u.id}", "amount_agorot": FEE,
                 "fee_agorot": 610, "method": "card", "status": "succeeded"} for u in units[:20]]
    factory.get_payments()                                       # create the shared mock before the threads start

    def worker(payload: dict):
        def run():
            session = core_db.new_session()
            try:
                core_db.begin_immediate(session)                 # exactly what the endpoint does
                webhooks.process_payment_payload(session, payload)
                session.commit()
            finally:
                session.close()
        return run

    errors = run_threads([worker(p) for p in payloads])
    assert errors == []
    fresh(db)
    assert numbers(db, building_id) == list(range(1, 24))
    assert db.scalar(select(func.count()).select_from(m.Expense).where(
        m.Expense.category == common.CLEARING_FEE_CATEGORY)) == 20
    for payment in db.scalars(select(m.Payment)):
        assert payments.allocated_total(db, payment.id) == payment.amount_agorot


def test_receipt_pdf_content_and_delivery(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    payment = payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE + 2_000,
                                      method="bank_transfer", source="manual")
    receipt = db.get(m.Receipt, payment.receipt_id)
    assert receipt.file_path == f"buildings/{bld.id}/receipts/receipt-000001.pdf" and receipt.sent_at is not None
    text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(files.get_storage().read(receipt.file_path))).pages)
    for expected in ("370.00", "350.00", "20.00"):
        assert expected in text
    payer = common.payers_of(db, unit.id)[0]
    rows = db.scalars(select(m.Outbox).where(m.Outbox.to_phone == payer.phone_e164)).all()
    assert [r.kind for r in rows] == [m.OutboxKind.DOCUMENT]
    assert rows[0].payload_json["file_path"] == receipt.file_path and "קבלה מספר 1" in rows[0].payload_json["caption"]
    # issuing again returns the same receipt
    assert receipts.issue_receipt(db, payment).id == receipt.id
    assert numbers(db, bld.id) == [1]


def test_receipt_without_a_file_is_rendered_on_demand(db, bld):
    unit = units_of(db, bld)[0]
    payment = payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE,
                                      method="cheque", source="manual")
    receipt = db.get(m.Receipt, payment.receipt_id)
    receipt.file_path = None                                     # as in rows loaded by the demo seed
    key = receipts.ensure_pdf(db, receipt)
    assert files.get_storage().read(key)[:5] == b"%PDF-"
