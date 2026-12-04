"""The functions package 4 (the WhatsApp agent) calls: balance, payment link, receipts,
payment status. They read; they never change a charge or a payment."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.billing import charges, common, payments, service
from app.core import models as m
from app.core import timeutil
from tests.billing.conftest import FEE, local, unit_by_number, units_of


@pytest.fixture
def scene(db, bld):
    timeutil.set_clock(lambda: local(2027, 1, 12, 9))
    charges.create_monthly_charges(db, bld.id, "2026-12")
    charges.create_monthly_charges(db, bld.id, "2027-01")
    return bld


def test_units_of_person(db, scene):
    unit4 = unit_by_number(db, scene, 4)
    tenant, owner = common.payers_of(db, unit4.id)[0], common.owners_of(db, unit4.id)[0]
    assert service.units_of_person(db, tenant.id) == [{"unit_id": unit4.id, "building_id": scene.id, "unit_number": "4",
                                                       "role": "tenant", "is_payer": True}]
    assert service.units_of_person(db, owner.id)[0]["role"] == "owner"
    assert service.units_of_person(db, 999_999) == []


def test_balance(db, scene):
    unit = units_of(db, scene)[0]
    owner = common.owners_of(db, unit.id)[0]
    balance = service.get_balance(db, unit.id, owner.id)
    assert (balance["balance_agorot"], balance["balance_ils"], balance["state"]) == (2 * FEE, "700.00", "debt")
    assert [(c["period"], c["open_agorot"], c["overdue"]) for c in balance["open_charges"]] == [
        ("2026-12", FEE, True), ("2027-01", FEE, True)]
    assert balance["open_charges"][0]["period_he"] == "דצמבר 2026" and balance["has_standing_charge"] is False
    payments.record_payment(db, building_id=scene.id, unit_id=unit.id, amount_agorot=2 * FEE + 4_000, method="cheque",
                            source="manual", send_receipt=False)
    after = service.get_balance(db, unit.id, owner.id)
    assert (after["balance_agorot"], after["balance_ils"], after["state"], after["open_charges"]) == (-4_000, "40.00", "credit", [])


def test_a_person_cannot_ask_about_another_unit(db, scene):
    units = units_of(db, scene)
    stranger = common.owners_of(db, units[5].id)[0]
    for call in (service.get_balance, service.get_payment_link, service.get_receipts, service.get_payment_status):
        with pytest.raises(service.NotAllowed):
            call(db, units[0].id, stranger.id)
    with pytest.raises(service.NotAllowed):
        service.send_receipt(db, 1, units[0].id, stranger.id)


def test_payment_link(db, scene):
    unit = units_of(db, scene)[0]
    owner = common.owners_of(db, unit.id)[0]
    link = service.get_payment_link(db, unit.id, owner.id)
    assert link["nothing_to_pay"] is False and link["amount_agorot"] == 2 * FEE and link["amount_ils"] == "700.00"
    assert "/mock/pay/" in link["url"] and link["bank"]["bank_account"] == "000123456"
    payments.record_payment(db, building_id=scene.id, unit_id=unit.id, amount_agorot=2 * FEE, method="cheque",
                            source="manual", send_receipt=False)
    assert service.get_payment_link(db, unit.id, owner.id)["nothing_to_pay"] is True


def test_receipts_owner_sees_all_tenant_sees_own(db, scene):
    unit4 = unit_by_number(db, scene, 4)
    tenant, owner = common.payers_of(db, unit4.id)[0], common.owners_of(db, unit4.id)[0]
    payments.record_payment(db, building_id=scene.id, unit_id=unit4.id, amount_agorot=FEE, method="bank_transfer",
                            source="manual", payer_person_id=owner.id, received_at=local(2026, 12, 9), send_receipt=False)
    payments.record_payment(db, building_id=scene.id, unit_id=unit4.id, amount_agorot=FEE, method="cheque",
                            source="manual", payer_person_id=tenant.id, received_at=local(2027, 1, 8), send_receipt=False)
    owner_view = service.get_receipts(db, unit4.id, owner.id)
    assert [(r["number"], r["amount_ils"], r["date"], r["method_he"]) for r in owner_view] == [
        (2, "350.00", "8.1.2027", "צ'ק"), (1, "350.00", "9.12.2026", "העברה בנקאית")]
    tenant_view = service.get_receipts(db, unit4.id, tenant.id)
    assert [r["number"] for r in tenant_view] == [2]
    # sending one receipt inside the conversation: at once, even on Shabbat
    before = db.scalar(select(func.count()).select_from(m.Outbox))
    timeutil.set_clock(lambda: local(2027, 1, 16, 22))                    # Saturday night
    assert service.send_receipt(db, tenant_view[0]["receipt_id"], unit4.id, tenant.id) is True
    row = db.scalars(select(m.Outbox).order_by(m.Outbox.id.desc())).first()
    assert db.scalar(select(func.count()).select_from(m.Outbox)) == before + 1
    assert (row.to_phone, row.kind, row.status, row.proactive) == (tenant.phone_e164, m.OutboxKind.DOCUMENT, m.OutboxStatus.SENT, False)
    with pytest.raises(service.NotAllowed):                               # the owner's receipt is not the tenant's to get
        service.send_receipt(db, owner_view[1]["receipt_id"], unit4.id, tenant.id)


def test_payment_status(db, scene):
    unit = units_of(db, scene)[0]
    owner = common.owners_of(db, unit.id)[0]
    status = service.get_payment_status(db, unit.id, owner.id)
    assert (status["period"], status["state"], status["open_ils"], status["last_payment"]) == ("2027-01", "open", "350.00", None)
    payments.record_payment(db, building_id=scene.id, unit_id=unit.id, amount_agorot=FEE + 10_000, method="bit",
                            source="webhook", fee_agorot=715, provider_payment_id="s1", send_receipt=False)
    status = service.get_payment_status(db, unit.id, owner.id)                  # December first, then part of January
    assert (status["state"], status["paid_agorot"], status["open_agorot"]) == ("partial", 10_000, 25_000)
    assert status["last_payment"]["amount_ils"] == "450.00" and status["last_payment"]["method_he"] == "Bit"
    assert service.get_payment_status(db, unit.id, owner.id, "2026-12")["state"] == "paid"
    assert service.get_payment_status(db, unit.id, owner.id, "2027-06")["state"] == "not_charged"


def test_service_functions_do_not_change_money_records(db, scene):
    unit = units_of(db, scene)[0]
    owner = common.owners_of(db, unit.id)[0]
    payments.record_payment(db, building_id=scene.id, unit_id=unit.id, amount_agorot=FEE, method="cheque",
                            source="manual", send_receipt=False)
    db.commit()

    def snapshot():
        return ([(c.id, c.amount_agorot, c.status) for c in db.scalars(select(m.Charge).order_by(m.Charge.id))],
                [(p.id, p.amount_agorot) for p in db.scalars(select(m.Payment).order_by(m.Payment.id))],
                [(a.id, a.charge_id, a.amount_agorot) for a in db.scalars(select(m.PaymentAllocation).order_by(m.PaymentAllocation.id))],
                db.scalar(select(func.count()).select_from(m.AuditLog)))

    before = snapshot()
    service.get_balance(db, unit.id, owner.id)
    service.get_payment_link(db, unit.id, owner.id)
    service.get_receipts(db, unit.id, owner.id)
    service.get_payment_status(db, unit.id, owner.id)
    db.commit()
    assert snapshot() == before
