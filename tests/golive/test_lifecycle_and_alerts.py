"""Package 8, items 6 and 7: the end of an engagement (notice, close, anonymise), lead
retention and the consent columns, and the WhatsApp alerts pushed to the owner."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.adapters.base import InboundMessage
from app.billing import charges, ledger, payments
from app.core import files, messaging, scheduler, timeutil, webhooks
from app.core import models as m
from app.dashboard import lifecycle, owner_push, routes_leads
from tests.conftest import fresh, make_building, make_user
from tests.sales.conftest import VALID_LEAD

NOON = datetime(2027, 1, 12, 10, 0, tzinfo=UTC)          # a Tuesday, inside the sending window


@pytest.fixture(autouse=True)
def clock_and_limiter():
    timeutil.set_clock(lambda: NOON)
    routes_leads.lead_limiter.reset()
    yield
    routes_leads.lead_limiter.reset()


def owner_alerts(db, kind: str | None = None) -> list[m.Outbox]:
    rows = db.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.TEMPLATE).order_by(m.Outbox.id)).all()
    rows = [r for r in rows if r.payload_json.get("template") == "owner_alert"]
    return [r for r in rows if kind is None or r.payload_json["params"]["kind"] == kind]


@pytest.fixture
def world(db):
    """Two buildings; A has history (charges, a payment with a receipt, a conversation, a ticket,
    an uploaded document, a debt letter); the admin (company owner); a person who lives in both."""
    a = make_building(db, "אלף", units=3, start_date=date(2026, 9, 1))
    b = make_building(db, "בית", units=2, start_date=date(2026, 9, 1))
    admin = make_user(db, "admin", None, "בעל החברה")
    chair = make_user(db, "committee", a, "יושבת ראש")
    units = db.scalars(select(m.Unit).where(m.Unit.building_id == a.id).order_by(m.Unit.id)).all()
    shared = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                       .where(m.UnitPerson.unit_id == units[2].id))
    other_unit = db.scalars(select(m.Unit).where(m.Unit.building_id == b.id)).first()
    db.add(m.UnitPerson(unit_id=other_unit.id, person_id=shared.id, role=m.UnitRole.OWNER, is_payer=False))
    charges.create_monthly_charges(db, a.id, "2027-01")
    payer = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                      .where(m.UnitPerson.unit_id == units[0].id))
    payments.record_payment(db, building_id=a.id, unit_id=units[0].id, amount_agorot=35_000, method="bank_transfer",
                            source="manual", payer_person_id=payer.id)
    db.commit()
    webhooks.process_inbound_message(db, InboundMessage(payer.phone_e164, "שלום, אני דוד מדירה 1 והטלפון שלי 050-9999999",
                                                        None, "life-msg-1", NOON))
    ticket = m.Ticket(building_id=a.id, reporter_person_id=payer.id, category="plumbing", urgency="normal",
                      location="ליד הדלת של משפחת כהן", description="נזילה, דיברתי עם השכן משה", status="new", opened_at=NOON)
    db.add(ticket)
    db.flush()
    photo = files.get_storage().save("inbound/2027-01/photo.jpg", b"jpeg")
    db.add(m.TicketEvent(ticket_id=ticket.id, type="opened", actor=f"person:{payer.id}",
                         data_json={"text": "נזילה", "reporter_phone": payer.phone_e164, "media_paths": [photo], "kind": None}))
    upload = files.get_storage().save(f"buildings/{a.id}/documents/protocol.pdf", b"%PDF protocol")
    db.add(m.Document(building_id=a.id, doc_type="committee_appointment", title="פרוטוקול", file_path=upload))
    case = m.DebtCase(building_id=a.id, unit_id=units[1].id, opened_at=NOON, stage="notice", total_agorot=35_000)
    db.add(case)
    db.flush()
    letter = files.get_storage().save(f"buildings/{a.id}/debt/letter.pdf", b"%PDF letter")
    db.add(m.DebtAction(debt_case_id=case.id, stage="notice", at=NOON, document_file_path=letter, delivery_proof="whatsapp:outbox:1"))
    db.commit()
    return {"a": a, "b": b, "admin": admin, "chair": chair, "units": units, "payer": payer, "shared": shared,
            "photo": photo, "upload": upload, "letter": letter, "ticket": ticket}


# ---- offboarding ------------------------------------------------------------------------------
def test_notice_sets_the_end_date_tells_everyone_and_closing_hands_over_the_data(db, world):
    a = world["a"]
    building = lifecycle.give_notice(db, a.id, by_person_id=world["chair"].person_id, next_contact="דנה לוי, יו\"ר הנציגות")
    db.commit()
    assert building.status == m.BuildingStatus.OFFBOARDING and building.end_date == date(2027, 2, 11)
    told = [r for r in db.scalars(select(m.Outbox)).all() if r.payload_json.get("template") == "service_termination"]
    assert len(told) == 4 and all(r.building_id == a.id and r.essential for r in told), "3 residents and the chair"
    params = told[0].payload_json["params"]
    assert params["end_date"] == "11.2.2027" or "2027" in params["end_date"]
    assert "יסתיים" in params["text"] and "דנה לוי" in params["text"]
    assert len(owner_alerts(db, "offboarding_notice")) == 1
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.give_notice(db, a.id)

    # the daily job closes it on the end date, not before
    assert scheduler.run_scheduled("anonymize_closed_buildings", datetime(2027, 2, 10, 1, 0, tzinfo=UTC)) is True
    fresh(db)
    assert db.get(m.Building, a.id).status == m.BuildingStatus.OFFBOARDING
    timeutil.set_clock(lambda: datetime(2027, 2, 11, 1, 0, tzinfo=UTC))
    scheduler.run_scheduled("anonymize_closed_buildings", datetime(2027, 2, 11, 1, 0, tzinfo=UTC))
    fresh(db)
    closed = db.get(m.Building, a.id)
    assert closed.status == m.BuildingStatus.CLOSED and closed.closed_at is not None and closed.anonymized_at is None
    export = [r for r in db.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT)).all()
              if "mesira" in r.payload_json["file_path"]]
    assert len(export) == 1 and export[0].to_phone == db.get(m.Person, world["chair"].person_id).phone_e164
    assert files.get_storage().read(export[0].payload_json["file_path"])[:2] == b"PK", "the hand-over ZIP"
    assert db.get(m.Building, world["b"].id).status == m.BuildingStatus.ACTIVE


def close(db, world, on: date = date(2027, 2, 11)) -> None:
    lifecycle.give_notice(db, world["a"].id)
    timeutil.set_clock(lambda: datetime(on.year, on.month, on.day, 1, 0, tzinfo=UTC))
    lifecycle.close_building(db, world["a"].id)
    db.commit()


def test_anonymisation_waits_90_days_removes_personal_data_and_keeps_the_books(db, world):
    a = world["a"]
    close(db, world)
    before = {name: db.scalar(select(func.count()).select_from(model)) for name, model in
              (("charges", m.Charge), ("payments", m.Payment), ("receipts", m.Receipt), ("allocations", m.PaymentAllocation))}
    totals_before = ledger.ledger_totals(db, a.id)
    receipt_file = db.scalar(select(m.Receipt.file_path))
    payer_id, payer_phone = world["payer"].id, world["payer"].phone_e164

    assert lifecycle.anonymize_due(db, datetime(2027, 5, 11, 1, 0, tzinfo=UTC)) == [], "day 89"
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.anonymize_building(db, world["b"].id)
    assert scheduler.run_scheduled("anonymize_closed_buildings", datetime(2027, 5, 12, 1, 0, tzinfo=UTC)) is True   # day 90
    fresh(db)

    building = db.get(m.Building, a.id)
    assert building.anonymized_at is not None
    payer = db.get(m.Person, payer_id)
    assert (payer.full_name, payer.phone_e164, payer.email) == (f"דייר לשעבר {payer_id}", None, None)
    shared = db.get(m.Person, world["shared"].id)
    assert shared.phone_e164 and "בעלים" in shared.full_name, "still lives in building B: untouched"
    admin_person = db.get(m.Person, world["admin"].person_id)
    assert admin_person.full_name == "בעל החברה" and admin_person.phone_e164
    assert db.get(m.User, world["chair"].id).active is False

    message = db.scalar(select(m.Message).where(m.Message.provider_message_id == "life-msg-1"))
    assert message.body == lifecycle.SCRUBBED
    everything = " ".join(str(v) for row in db.scalars(select(m.Outbox).where(m.Outbox.building_id == a.id)) for v in (row.to_phone, row.payload_json))
    assert payer_phone not in everything and "050-9999999" not in everything and "בעלים אלף" not in everything
    ticket = db.get(m.Ticket, world["ticket"].id)
    assert "כהן" not in (ticket.description + str(ticket.location)) and "משה" not in ticket.description
    event = db.scalar(select(m.TicketEvent).where(m.TicketEvent.ticket_id == ticket.id))
    assert "reporter_phone" not in event.data_json and "text" not in event.data_json
    storage = files.get_storage()
    assert not storage.exists(world["photo"]) and not storage.exists(world["upload"]) and not storage.exists(world["letter"])
    assert db.scalar(select(func.count()).select_from(m.Document).where(m.Document.building_id == a.id)) == 0
    assert db.scalar(select(m.DebtAction.document_file_path)) is None
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.building_id == a.id, m.AuditLog.ip.is_not(None))) == 0

    # the accounting records are all there, to the agora
    after = {name: db.scalar(select(func.count()).select_from(model)) for name, model in
             (("charges", m.Charge), ("payments", m.Payment), ("receipts", m.Receipt), ("allocations", m.PaymentAllocation))}
    assert after == before and ledger.ledger_totals(db, a.id) == totals_before
    assert storage.exists(receipt_file), "a receipt is an accounting document: kept"
    assert db.scalar(select(func.count()).select_from(m.DebtCase)) == 1 and db.scalar(select(func.count()).select_from(m.DebtAction)) == 1
    record = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "building_anonymized"))
    assert record.after_json["persons"] == 3 and record.after_json["messages"] >= 1

    assert lifecycle.anonymize_building(db, a.id) == {"already": True}, "running twice changes nothing"
    assert db.scalars(select(m.Person).where(m.Person.id.in_(
        select(m.UnitPerson.person_id).join(m.Unit).where(m.Unit.building_id == world["b"].id)))).first().phone_e164


def test_person_shared_with_a_building_is_anonymised_only_after_both_are_gone(db, world):
    close(db, world)
    lifecycle.anonymize_building(db, world["a"].id)
    shared_id = world["shared"].id
    assert db.get(m.Person, shared_id).phone_e164
    b = world["b"]
    b.status, b.end_date = m.BuildingStatus.CLOSED, date(2027, 1, 1)
    db.flush()
    lifecycle.anonymize_building(db, b.id)
    assert db.get(m.Person, shared_id).phone_e164 is None


# ---- leads: consent columns, retention, deletion -----------------------------------------------
def test_lead_consent_is_on_the_row_and_still_in_the_audit_log(client, db):
    answer = client.post("/leads", json={**VALID_LEAD, "email": "vaad@example.test"})
    assert answer.status_code == 201
    fresh(db)
    lead = db.get(m.Lead, answer.json()["lead_id"])
    assert lead.consent_version == routes_leads.CONSENT_VERSION and lead.consent_at == NOON
    assert (lead.city, lead.email, lead.notes, lead.do_not_contact_at) == ("חולון", "vaad@example.test", None, None)
    audit_row = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "lead_consent", m.AuditLog.entity_id == lead.id))
    assert audit_row.after_json["consent_version"] == lead.consent_version and audit_row.after_json["given_at"] == NOON.isoformat()
    assert client.post("/leads", json={**VALID_LEAD, "phone": "050-1112223", "email": "not-an-email"}).status_code == 422


def test_leads_are_deleted_after_the_promised_period_and_on_request(client, db):
    old = client.post("/leads", json=VALID_LEAD).json()["lead_id"]
    timeutil.set_clock(lambda: NOON + timedelta(days=200))
    recent = client.post("/leads", json={**VALID_LEAD, "phone": "050-7654399"}).json()["lead_id"]
    fresh(db)
    old_pdf = db.get(m.Lead, old).quote_pdf_path
    assert files.get_storage().exists(old_pdf)

    almost = NOON + timedelta(days=364)
    assert scheduler.run_scheduled("purge_expired_leads", almost) is True
    fresh(db)
    assert db.get(m.Lead, old) is not None, "still inside the 12 months of landing/privacy.html"
    after = NOON + timedelta(days=367)
    scheduler.run_scheduled("purge_expired_leads", after)
    fresh(db)
    assert db.get(m.Lead, old) is None and db.get(m.Lead, recent) is not None
    assert not files.get_storage().exists(old_pdf), "the quote PDF goes with the lead"
    consent = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "lead_consent", m.AuditLog.entity_id == old))
    assert consent is not None and consent.ip is None, "the consent record stays, without the address"
    purged = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "leads_purged"))
    assert purged.after_json == {"deleted": 1, "older_than_months": 12}

    assert lifecycle.delete_lead(db, recent) is True and lifecycle.delete_lead(db, recent) is False
    db.commit()
    assert db.scalar(select(func.count()).select_from(m.Lead)) == 0


def test_owner_screen_keeps_notes_and_do_not_contact_and_deletes(client, db):
    from tests.conftest import auth_headers

    admin = make_user(db, "admin", None, "בעל החברה")
    db.commit()
    lead_id = client.post("/leads", json=VALID_LEAD).json()["lead_id"]
    headers = auth_headers(admin)
    assert client.post(f"/admin/leads/{lead_id}/notes", data={"notes": "שיחה ב-12.1, לחזור אחרי האסיפה", "do_not_contact": "1"},
                       headers=headers, follow_redirects=False).status_code == 303
    fresh(db)
    lead = db.get(m.Lead, lead_id)
    assert lead.notes.startswith("שיחה") and lead.do_not_contact_at == NOON
    page = client.get("/admin/leads", headers=headers)
    assert "שיחה ב-12.1" in page.text and "ביקש/ה שלא נפנה עוד" in page.text and "אישר/ה שנחזור" in page.text
    # deleting needs the second step of the form: without `confirm` nothing is deleted
    for unconfirmed in ({}, {"confirm": ""}, {"confirm": "0"}):
        refused = client.post(f"/admin/leads/{lead_id}/delete", data=unconfirmed, headers=headers, follow_redirects=False)
        assert refused.status_code == 303 and refused.headers["location"] == "/admin/leads"
        fresh(db)
        assert db.get(m.Lead, lead_id) is not None
    assert "צריך לאשר את המחיקה" in client.post(f"/admin/leads/{lead_id}/delete", headers=headers).text
    assert '<input type="hidden" name="confirm" value="1">' in page.text and "כן, למחוק" in page.text
    assert client.post(f"/admin/leads/{lead_id}/delete", data={"confirm": "1"}, headers=headers, follow_redirects=False).status_code == 303
    fresh(db)
    assert db.get(m.Lead, lead_id) is None
    assert client.post("/admin/leads/999/delete", headers=headers).status_code == 404
    assert client.post("/admin/leads/999/delete", data={"confirm": "1"}, headers=headers).status_code == 404
    assert client.post(f"/admin/leads/{lead_id}/notes", data={"notes": "x"}).status_code in (401, 403), "owner only"


# ---- alerts pushed to the owner ------------------------------------------------------------------
def test_new_lead_is_pushed_to_the_owner_and_nothing_goes_to_the_lead(client, db):
    admin = make_user(db, "admin", None, "בעל החברה")
    db.commit()
    lead_id = client.post("/leads", json=VALID_LEAD).json()["lead_id"]
    client.post("/leads", json=VALID_LEAD)                       # the double submit of the same form
    fresh(db)
    [alert] = owner_alerts(db, "new_lead")
    assert alert.to_phone == db.get(m.Person, admin.person_id).phone_e164 and alert.essential
    text = alert.payload_json["params"]["text"]
    assert "דנה לוי" in text and "24 דירות" in text and "936" in text and "050-7654321" in text
    assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.to_phone == "+972507654321")) == 0, \
        "the system sends nothing to the lead (plan 2.7)"
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "new_lead")).after_json["lead_id"] == lead_id


def test_lead_is_saved_even_when_the_alert_cannot_be_sent(client, db, monkeypatch):
    monkeypatch.setattr(owner_push, "new_lead", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("outbox down")))
    assert client.post("/leads", json=VALID_LEAD).status_code == 201
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Lead)) == 1


def test_failed_scheduled_job_is_pushed_to_the_owner_once(db, monkeypatch):
    admin = make_user(db, "admin", None, "בעל החברה")
    db.commit()

    def boom(_db, _now):
        raise RuntimeError("no such column: demo failure")

    monkeypatch.setitem(scheduler._handlers, "company_invoices", boom)
    with pytest.raises(RuntimeError):
        scheduler.run_scheduled("company_invoices", NOON)
    assert scheduler.run_scheduled("company_invoices", NOON) is False, "the run key is used: the job does not run again by itself"
    fresh(db)
    [alert] = owner_alerts(db, "job_failed")
    text = alert.payload_json["params"]["text"]
    assert alert.to_phone == db.get(m.Person, admin.person_id).phone_e164
    assert "חשבוניות החברה" in text and "company_invoices:2027-01" in text and "demo failure" not in text, "plain Hebrew, no stack trace"
    record = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "job_failed"))
    assert "demo failure" in record.after_json["error"], "the technical detail is kept for the screen"
    job = db.scalar(select(m.Job).where(m.Job.name == "company_invoices"))
    assert job.status == m.JobStatus.FAILED


def test_job_without_run_key_alerts_once_an_hour_through_the_scheduler_thread(db, monkeypatch):
    make_user(db, "admin", None, "בעל החברה")
    db.commit()
    monkeypatch.setitem(scheduler._handlers, "outbox_dispatch", lambda _db, _now: (_ for _ in ()).throw(RuntimeError("down")))
    scheduler._safe_run("outbox_dispatch")
    scheduler._safe_run("outbox_dispatch")
    fresh(db)
    assert len(owner_alerts(db, "job_failed")) == 1


def test_blocked_debt_ladder_step_is_pushed_with_the_apartment_and_a_hint(db):
    """A building without a committee chair cannot fill the official notice of day 30: the step
    is blocked. The owner gets ONE message that names the building and says what to fix,
    not a daily "job failed"."""
    admin = make_user(db, "admin", None, "בעל החברה")
    building = make_building(db, "גימל", units=1, start_date=date(2026, 9, 1))
    charges.create_monthly_charges(db, building.id, "2026-12")
    db.commit()
    day = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
    failed_on = []
    for _ in range(26):                                   # day 10, day 20, then day 30 fails, and the days after it
        timeutil.set_clock(lambda d=day: d)
        try:
            scheduler.run_scheduled("debt_ladder", day)
        except RuntimeError:
            failed_on.append(day.date())
        day += timedelta(days=1)
    assert failed_on[0] == date(2026, 12, 31) and len(failed_on) == 6, "blocked on day 30 and every day after it"
    fresh(db)
    blocked = owner_alerts(db, "debt_step_blocked")
    assert len(blocked) == 2, "once a week, not once a day (31.12 and 4.1 are in different weeks)"
    text = blocked[0].payload_json["params"]["text"]
    assert building.address in text and "נחסם" in text and "יושב ראש" in text
    assert blocked[0].to_phone == db.get(m.Person, admin.person_id).phone_e164
    assert owner_alerts(db, "job_failed") == [], "the specific alert replaces the general one"
    assert db.scalar(select(func.count()).select_from(m.Job).where(m.Job.name == "debt_ladder", m.Job.status == m.JobStatus.FAILED)) == 6


def test_owner_alert_respects_nothing_but_is_essential(db):
    """An owner who wrote "הסר" as a resident still gets operational alerts."""
    admin = make_user(db, "admin", None, "בעל החברה")
    person = db.get(m.Person, admin.person_id)
    person.comms_level = m.CommsLevel.ESSENTIAL_ONLY
    lead = m.Lead(contact_name="רון", phone="+972501231231", address="הגפן 3", units_count=12)
    db.add(lead)
    db.flush()
    assert owner_push.new_lead(db, lead, "590 ₪") == 1
    row = owner_alerts(db, "new_lead")[0]
    assert row.status != m.OutboxStatus.SUPPRESSED and messaging.is_essential("template", row.payload_json)


# ---- going live with a building: activation and the welcome message ------------------------------
def test_activation_needs_a_committee_sets_the_free_month_and_welcomes_every_resident_once(db):
    make_user(db, "admin", None, "בעל החברה")
    building = make_building(db, "דלת", units=3)
    building.status = m.BuildingStatus.ONBOARDING
    db.flush()
    with pytest.raises(lifecycle.LifecycleError, match="committee"):
        lifecycle.activate_building(db, building.id)
    make_user(db, "committee", building, "יושבת ראש")
    active = lifecycle.activate_building(db, building.id)
    db.commit()
    assert (active.status, active.start_date, active.free_until) == (m.BuildingStatus.ACTIVE, date(2027, 1, 12), date(2027, 1, 31))
    assert db.scalar(select(func.count()).select_from(m.Charge).where(m.Charge.building_id == building.id, m.Charge.period == "2027-01")) == 3
    welcome = [r for r in db.scalars(select(m.Outbox)).all() if r.payload_json.get("template") == "resident_welcome"]
    assert len(welcome) == 4, "three owners and the chair"
    params = welcome[0].payload_json["params"]
    text = params["text"]
    assert "עוזר אוטומטי (AI)" in text and building.address in text and params["privacy_notice_url"] in text
    assert "/mock/pay/" in params["payment_link"], "January's charge exists, so the welcome carries the payment link"
    assert "{{" not in text
    assert db.scalar(select(func.count()).select_from(m.Person).where(m.Person.whatsapp_opt_in_at.is_not(None))) == 4
    assert lifecycle.send_welcome(db, building.id) == 0, "never twice to the same person"
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.activate_building(db, building.id)
