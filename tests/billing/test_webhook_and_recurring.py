"""The payments webhook end to end, standing monthly charges, and the billing jobs."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.billing import charges, common, jobs, payments, recurring
from app.core import models as m
from app.core import scheduler, timeutil
from tests.billing.conftest import FEE, local, make_billing_building, outbox_texts, units_of
from tests.conftest import fresh


def test_payment_link_to_receipt_through_http(client, db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    link = payments.payment_link(db, unit.id)
    db.commit()
    assert link.amount_agorot == FEE
    response = client.get(link.url.replace("http://testserver", "") + "?method=bit&recurring=true")
    assert response.status_code == 200
    fresh(db)
    payment = db.scalars(select(m.Payment)).one()
    assert (payment.amount_agorot, payment.method, payment.source) == (FEE, m.PaymentMethod.BIT, m.PaymentSource.WEBHOOK)
    assert payment.fee_agorot == round(FEE * 0.017) + 120
    assert payments.unit_balance(db, unit.id) == 0
    assert db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id)).one().status == m.ChargeStatus.PAID
    assert db.scalars(select(m.Receipt)).one().number == 1
    fee = db.scalars(select(m.Expense)).one()
    assert (fee.category, fee.amount_agorot) == (common.CLEARING_FEE_CATEGORY, payment.fee_agorot)
    mandate = db.scalars(select(m.RecurringMandate)).one()
    assert mandate.unit_id == unit.id and mandate.provider_token.startswith("mocktok_") and mandate.status == m.MandateStatus.ACTIVE
    # the same webhook again changes nothing (package 2 criterion 4 still holds with the hook)
    payload = {"provider_payment_id": payment.provider_payment_id, "unit_ref": f"{bld.id}:{unit.id}",
               "amount_agorot": FEE, "fee_agorot": payment.fee_agorot, "method": "bit", "status": "succeeded"}
    assert client.post("/webhooks/payments", json=payload).json()["created"] is False
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 1
    assert db.scalar(select(func.count()).select_from(m.Receipt)) == 1
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 1
    # the token is masked in the audit log
    audit_row = db.scalars(select(m.AuditLog).where(m.AuditLog.entity == "recurring_mandates")).first()
    assert audit_row.after_json["provider_token"] == "***"


def test_declined_link_records_nothing(client, db, bld):
    unit = units_of(db, bld)[0]
    link = payments.payment_link(db, unit.id, amount_agorot=35_013)          # the mock declines ...13
    db.commit()
    assert client.get(link.url.replace("http://testserver", "")).status_code == 402
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 0
    assert db.scalar(select(func.count()).select_from(m.Receipt)) == 0


def test_refund_event_reverses_the_payment(client, db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    base = {"provider_payment_id": "pay_r1", "unit_ref": f"{bld.id}:{unit.id}", "amount_agorot": FEE, "fee_agorot": 610,
            "method": "card"}
    db.commit()
    assert client.post("/webhooks/payments", json={**base, "status": "succeeded"}).status_code == 200
    assert client.post("/webhooks/payments", json={**base, "status": "refunded"}).status_code == 200
    assert client.post("/webhooks/payments", json={**base, "status": "refunded"}).status_code == 200      # twice
    fresh(db)
    assert sorted(p.amount_agorot for p in db.scalars(select(m.Payment))) == [-FEE, FEE]
    assert payments.unit_balance(db, unit.id) == FEE
    assert db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id)).one().status == m.ChargeStatus.OPEN
    for payment in db.scalars(select(m.Payment)):
        assert payments.allocated_total(db, payment.id) == payment.amount_agorot


def test_mandate_registration_keeps_one_active_mandate(db, bld):
    unit = units_of(db, bld)[0]
    first = recurring.register_mandate(db, unit.id, None, "mocktok_a")
    assert recurring.register_mandate(db, unit.id, None, "mocktok_a").id == first.id
    second = recurring.register_mandate(db, unit.id, None, "mocktok_b")
    assert first.status == m.MandateStatus.CANCELLED and recurring.active_mandate(db, unit.id).id == second.id
    assert recurring.cancel_all_for_building(db, bld.id) == 1
    assert recurring.active_mandate(db, unit.id) is None


def test_recurring_charge_pays_this_month_only_and_never_twice(db, bld):
    charges.create_monthly_charges(db, bld.id, "2026-12")       # an older debt: not taken from the card
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    mandate = recurring.register_mandate(db, unit.id, common.payers_of(db, unit.id)[0].id, "mocktok_x")
    now = local(2027, 1, 1, 9)
    run = recurring.charge_recurring(db, now)
    assert run.charged == [mandate.id] and run.period == "2027-01"
    payment = db.scalars(select(m.Payment)).one()
    assert (payment.amount_agorot, payment.method, payment.fee_agorot) == (FEE, m.PaymentMethod.CARD, round(FEE * 0.014) + 120)
    assert mandate.last_charged_period == "2027-01"
    # allocation is oldest first, so the money covers December; the unit still owes one month
    assert payments.unit_balance(db, unit.id) == FEE
    again = recurring.charge_recurring(db, now)
    assert again.charged == [] and db.scalar(select(func.count()).select_from(m.Payment)) == 1
    assert db.scalar(select(func.count()).select_from(m.Receipt)) == 1


def test_failed_recurring_charge_is_retried_after_three_days_then_stopped(db):
    building = make_billing_building(db, units=2, fee=35_013)   # the mock declines amounts ending in 13
    charges.create_monthly_charges(db, building.id, "2027-01")
    unit = units_of(db, building)[0]
    payer = common.payers_of(db, unit.id)[0]
    mandate = recurring.register_mandate(db, unit.id, payer.id, "mocktok_y")
    assert recurring.charge_recurring(db, local(2027, 1, 1, 9)).failed == [mandate.id]
    assert mandate.fail_count == 1 and mandate.status == m.MandateStatus.ACTIVE
    for day in (2, 3):                                           # too early for the second attempt
        run = recurring.retry_failed_charges(db, local(2027, 1, day, 9, 30))
        assert run.stopped == [] and mandate.fail_count == 1
    run = recurring.retry_failed_charges(db, local(2027, 1, 4, 9, 30))
    assert run.stopped == [mandate.id]
    assert mandate.status == m.MandateStatus.FAILED and mandate.fail_count == 2
    assert db.scalar(select(func.count()).select_from(m.Payment)) == 0
    texts = outbox_texts(db, payer.phone_e164)
    assert len(texts) == 1 and "החיוב הקבוע הופסק" in texts[0] and "/mock/pay/" in texts[0]
    # a stopped mandate is not charged next month
    charges.create_monthly_charges(db, building.id, "2027-02")
    assert recurring.charge_recurring(db, local(2027, 2, 1, 9)).failed == []


def test_retry_succeeds_when_the_card_works_again(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    unit = units_of(db, bld)[0]
    mandate = recurring.register_mandate(db, unit.id, None, "badtoken")       # not a valid mock token: declined
    assert recurring.charge_recurring(db, local(2027, 1, 1, 9)).failed == [mandate.id]
    mandate.provider_token = "mocktok_fixed"
    run = recurring.retry_failed_charges(db, local(2027, 1, 4, 9, 30))
    assert run.charged == [mandate.id] and mandate.fail_count == 0 and mandate.status == m.MandateStatus.ACTIVE
    assert payments.unit_balance(db, unit.id) == 0


def test_payment_requests_go_to_payers_without_a_standing_charge_once(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    units = units_of(db, bld)
    recurring.register_mandate(db, units[0].id, None, "mocktok_z")              # unit 1: standing charge
    payments.record_payment(db, building_id=bld.id, unit_id=units[1].id, amount_agorot=FEE, method="cheque",
                            source="manual", send_receipt=False)                 # unit 2: already paid
    db.commit()
    with timeutil.frozen_time(datetime(2027, 1, 3, 10, 0)):                       # a Sunday morning
        assert scheduler.run_scheduled("send_payment_requests", local(2027, 1, 3, 10)) is True
        fresh(db)
        requests = db.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.TEMPLATE)).all()
        assert len(requests) == 22 and {r.status for r in requests} == {m.OutboxStatus.SENT}
        tenant = common.payers_of(db, units[3].id)[0]                           # unit 4 is paid by its tenant
        assert tenant.full_name == "עדי שחר"
        text = outbox_texts(db, tenant.phone_e164)[0]
        assert "350.00 ₪" in text and "/mock/pay/" in text and "000123456" in text and "הודעה אוטומטית" in text
        owner4 = common.owners_of(db, units[3].id)[0]
        assert outbox_texts(db, owner4.phone_e164) == []                         # the owner is not asked while the tenant pays
        # running the body again sends nothing new
        jobs.send_payment_requests(db, local(2027, 1, 3, 10))
        db.commit()
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.kind == m.OutboxKind.TEMPLATE)) == 22


def test_payment_requests_wait_for_the_sending_window_on_shabbat(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-05")
    db.commit()
    saturday = datetime(2027, 5, 1, 10, 0)                                        # 1 May 2027 is a Saturday
    with timeutil.frozen_time(saturday):
        scheduler.run_scheduled("send_payment_requests", timeutil.utcnow())
        fresh(db)
        rows = db.scalars(select(m.Outbox)).all()
        assert len(rows) == 24 and {r.status for r in rows} == {m.OutboxStatus.QUEUED}


def test_collection_status_goes_to_the_committee_without_unit_details(db, bld):
    charges.create_monthly_charges(db, bld.id, "2027-01")
    units = units_of(db, bld)
    for unit in units[:18]:
        payments.record_payment(db, building_id=bld.id, unit_id=unit.id, amount_agorot=FEE, method="bank_transfer",
                                source="manual", send_receipt=False)
    payments.record_payment(db, building_id=bld.id, unit_id=units[18].id, amount_agorot=10_000, method="cheque",
                            source="manual", send_receipt=False)
    db.commit()
    with timeutil.frozen_time(datetime(2027, 1, 10, 9, 0)):
        assert scheduler.run_scheduled("collection_status_to_committee", timeutil.utcnow()) is True
    fresh(db)
    chair, treasurer = common.committee_people(db, bld.id)
    for person in (chair, treasurer):
        text = outbox_texts(db, person.phone_e164)[0]
        assert "6,400.00 ₪ מתוך 8,400.00 ₪ (76.19%)" in text
        assert "שילמו במלואו: 18" in text and "שילמו חלק: 1" in text and "טרם שילמו: 5" in text
        assert "2,000.00 ₪ ב-6 דירות" in text
    resident = common.payers_of(db, units[20].id)[0]
    assert outbox_texts(db, resident.phone_e164) == []                           # residents never get it


def test_billing_jobs_are_registered_and_one_failing_building_does_not_block_the_other(db, bld, monkeypatch):
    for name in ("create_monthly_charges", "charge_recurring", "send_payment_requests", "retry_failed_charges",
                 "debt_ladder", "collection_status_to_committee", "company_invoices"):
        assert name in scheduler.registered_jobs()
    broken = make_billing_building(db, units=2, areas=[50.0, 60.0], name="שבור 1", fee_method=m.FeeMethod.BY_AREA)
    units_of(db, broken)[0].area_sqm = None                                       # by_area cannot be computed
    db.commit()
    try:
        scheduler.run_scheduled("create_monthly_charges", datetime(2027, 1, 25, 6, 0, tzinfo=UTC))
        raised = False
    except RuntimeError as exc:
        raised = True
        assert f"building {broken.id}" in str(exc)
    assert raised
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Charge).where(m.Charge.building_id == bld.id)) == 24
    job = db.scalars(select(m.Job).where(m.Job.name == "create_monthly_charges")).one()
    assert job.status == m.JobStatus.FAILED
    # after the data is fixed, the failed job is retried and only the missing charges are added
    units_of(db, broken)[0].area_sqm = 50.0
    db.commit()
    moment = datetime(2027, 1, 25, 6, 0, tzinfo=UTC)
    assert scheduler.run_once("create_monthly_charges", "create_monthly_charges:2027-01",
                              lambda: _run(moment), retry_failed=True) is True
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Charge)) == 26


def _run(moment):
    from app.core import db as core_db

    with core_db.session_scope() as session:
        scheduler.registered_jobs()["create_monthly_charges"](session, moment)
