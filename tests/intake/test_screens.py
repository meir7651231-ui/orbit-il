"""The committee screens of the e-mail intake: who gets in, and the whole flow by clicks."""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, select

from app.core import models as m
from app.intake import bills, trust
from tests.conftest import auth_headers, fresh
from tests.intake.conftest import SUPPLIER, fixture_text, mail, pdf_of, post, water_bill

HTML = {"Accept": "text/html"}
PDF = "application/pdf"


def h(user) -> dict:
    return {**auth_headers(user), **HTML}


def flash(response) -> str:
    import base64
    import json

    assert response.status_code == 303, f"{response.status_code}: {response.text[-300:]}"
    raw = response.cookies.get("flash") or ""
    return json.loads(base64.urlsafe_b64decode(raw.strip('"').encode()))[1] if raw else ""


def test_only_the_buildings_committee_and_the_owner_see_the_screens(client, db, world):
    a, b = world["a"], world["b"]
    for path in ("/mail", "/utilities", "/inspections", "/weather"):
        assert client.get(f"/dashboard/{a.id}{path}", headers=h(world["committee_a"])).status_code == 200, path
        assert client.get(f"/dashboard/{a.id}{path}", headers=h(world["admin"])).status_code == 200, path
        assert client.get(f"/dashboard/{a.id}{path}", headers=h(world["committee_b"])).status_code == 403, path
        assert client.get(f"/dashboard/{a.id}{path}", headers=h(world["owner_a"])).status_code == 403, "an apartment owner sees none of this"
        assert client.get(f"/dashboard/{b.id}{path}", headers=h(world["owner_a"])).status_code == 403
        assert client.get(f"/dashboard/{a.id}{path}", headers=HTML).status_code == 401
    for path in ("/mail/senders", "/mail/address", "/mail/bills/1", "/mail/messages/1/release", "/mail/messages/1/reject",
                 "/utilities/leak-check", "/inspections/1/record", "/inspections/1/configure", "/weather"):
        assert client.post(f"/dashboard/{a.id}{path}", headers=h(world["committee_b"])).status_code == 403, path
        assert client.post(f"/dashboard/{a.id}{path}", headers=h(world["owner_a"])).status_code == 403, path


def test_records_of_another_building_cannot_be_reached_through_ones_own_path(client, db, world):
    post(client, mail(world["to_b"], sender="x@y.example.test", files=[("bill.pdf", PDF, pdf_of(water_bill()))]))
    fresh(db)
    message = db.scalars(select(m.MailMessage)).one()
    attachment = db.scalars(select(m.MailAttachment)).one()
    a = world["a"].id
    user = h(world["committee_a"])
    assert client.post(f"/dashboard/{a}/mail/messages/{message.id}/release", headers=user).status_code == 404
    assert client.post(f"/dashboard/{a}/mail/messages/{message.id}/reject", headers=user).status_code == 404
    assert client.get(f"/dashboard/{a}/mail/attachments/{attachment.id}", headers=user).status_code == 404
    sender = trust.approve_sender(db, world["b"].id, "z@y.example.test", by_person_id=None)
    db.commit()
    assert client.post(f"/dashboard/{a}/mail/senders/{sender.id}/remove", headers=user).status_code == 404
    assert "x@y.example.test" not in client.get(f"/dashboard/{a}/mail", headers=user).text
    assert "x@y.example.test" in client.get(f"/dashboard/{world['b'].id}/mail", headers=h(world["committee_b"])).text


def test_the_queue_shows_why_a_message_waits_and_a_person_confirms_corrects_or_rejects(client, db, world):
    a, user = world["a"].id, h(world["committee_a"])
    page = client.get(f"/dashboard/{a}/mail", headers=user).text
    assert world["to_a"] in page and SUPPLIER in page and "אין הודעות שממתינות" in page
    post(client, mail(world["to_a"], files=[("bill.pdf", PDF, pdf_of(water_bill(total="1,900.00")))]))
    page = client.get(f"/dashboard/{a}/mail", headers=user).text
    assert "הסכומים אינם מסתדרים" in page and "663300917" in page and "רמת הביטחון בקריאה: 50" in page
    fresh(db)
    bill = db.scalars(select(m.UtilityBill)).one()
    attachment = db.scalars(select(m.MailAttachment)).one()
    file = client.get(f"/dashboard/{a}/mail/attachments/{attachment.id}", headers=user)
    assert file.status_code == 200 and file.content.startswith(b"%PDF-") and "attachment" in file.headers["content-disposition"]
    assert file.headers["x-content-type-options"] == "nosniff"
    form = {"utility": "water", "supplier_name": "מי הדוגמה", "document_number": "663300917", "amount": "1,500.00",
            "amount_net": "1,271.19", "vat": "228.81", "period_start": "2026-09-01", "period_end": "2026-10-31", "consumption": "120.5",
            "consumption_unit": "m3"}
    bad = client.post(f"/dashboard/{a}/mail/bills/{bill.id}", data={**form, "amount": "abc", "action": "confirm"}, headers=user, follow_redirects=False)
    assert "אינו תקין" in flash(bad)
    saved = client.post(f"/dashboard/{a}/mail/bills/{bill.id}", data={**form, "action": "save"}, headers=user, follow_redirects=False)
    assert "עדיין ממתין" in flash(saved)
    fresh(db)
    assert db.get(m.UtilityBill, bill.id).amount_agorot == 150_000 and db.scalar(select(func.count()).select_from(m.Expense)) == 0
    done = client.post(f"/dashboard/{a}/mail/bills/{bill.id}", data={**form, "action": "confirm"}, headers=user, follow_redirects=False)
    assert "נרשם כהוצאה" in flash(done)
    fresh(db)
    expense = db.scalars(select(m.Expense)).one()
    assert (expense.amount_agorot, expense.status, expense.building_id) == (150_000, m.ExpenseStatus.PENDING_APPROVAL, a)
    assert db.scalars(select(m.MailMessage)).one().status == "processed"
    assert "אין הודעות שממתינות" in client.get(f"/dashboard/{a}/mail", headers=user).text
    again = client.post(f"/dashboard/{a}/mail/bills/{bill.id}", data={**form, "action": "reject"}, headers=user, follow_redirects=False)
    assert "רק חשבון שממתין" in flash(again)


def test_quarantine_is_explained_and_approving_a_sender_takes_a_person(client, db, world):
    a, user = world["a"].id, h(world["committee_a"])
    post(client, mail(world["to_a"], sender="bills@gas.example.test", files=[("bill.pdf", PDF, pdf_of(fixture_text("gas_supplier_synthetic.txt")))]))
    page = client.get(f"/dashboard/{a}/mail", headers=user).text
    assert "אינו ברשימת השולחים המאושרים" in page and "ההודעה בהסגר" in page and "bills@gas.example.test" in page
    refused = client.post(f"/dashboard/{a}/mail/senders", data={"pattern": "gmail.com"}, headers=user, follow_redirects=False)
    assert "אי אפשר לאשר מתחם" in flash(refused)
    ok = client.post(f"/dashboard/{a}/mail/senders", data={"pattern": "gas.example.test", "label": "גז הדוגמה", "utility": "gas"}, headers=user, follow_redirects=False)
    assert "השולח אושר" in flash(ok)
    fresh(db)
    sender = trust.match_sender(db, a, "bills@gas.example.test")
    assert sender.pattern == "@gas.example.test" and sender.approved_by_person_id == world["committee_a"].person_id
    message = db.scalars(select(m.MailMessage)).one()
    assert message.status == "quarantined", "approving a sender does not process what already waits"
    released = client.post(f"/dashboard/{a}/mail/messages/{message.id}/release", headers=user, follow_redirects=False)
    assert "ממתין לאישור" in flash(released)
    fresh(db)
    bill = db.scalars(select(m.UtilityBill)).one()
    assert (bill.utility, bill.amount_agorot, bill.status) == ("gas", 59_000, "pending_review")
    # the next message from the approved, verified sender is read by itself
    post(client, mail(world["to_a"], sender="bills@gas.example.test", message_id="<n2@gas>",
                      files=[("b2.pdf", PDF, pdf_of(fixture_text("gas_supplier_synthetic.txt").replace("7781234", "7781299").replace("01/10/2026 - 30/11/2026", "01/12/2026 - 31/01/2027")))]))
    fresh(db)
    assert db.scalars(select(m.MailMessage).order_by(m.MailMessage.id.desc())).first().status == "needs_review"
    rejected = client.post(f"/dashboard/{a}/mail/messages/{message.id}/reject", headers=user, follow_redirects=False)
    assert "נדחתה" in flash(rejected)
    fresh(db)
    assert db.get(m.UtilityBill, bill.id).status == "rejected" and db.scalar(select(func.count()).select_from(m.Expense)) == 0


def test_replacing_the_address_is_the_owners(client, db, world):
    a = world["a"].id
    assert client.post(f"/dashboard/{a}/mail/address", headers=h(world["committee_a"]), follow_redirects=False).status_code == 403
    assert "הוחלפה" in flash(client.post(f"/dashboard/{a}/mail/address", headers=h(world["admin"]), follow_redirects=False))
    fresh(db)
    assert trust.full_address(trust.address_of(db, a)) != world["to_a"]


def confirmed(db, building_id, user, number, start, end, m3, total, vendor=None) -> m.UtilityBill:
    bill = m.UtilityBill(building_id=building_id, utility="water", supplier_name="מי הדוגמה", document_number=number,
                         period_start=start, period_end=end, amount_agorot=total, consumption_milli=m3 * 1000, consumption_unit="m3",
                         confidence=100, method="manual", status="pending_review")
    db.add(bill)
    db.flush()
    return bills.confirm(db, bill, person_id=user.person_id)


def test_a_bill_clearly_above_the_buildings_own_pattern_alerts_with_the_numbers_and_offers_a_leak_check(client, db, world):
    a, user = world["a"], world["committee_a"]
    periods = [(date(2025, 11, 1), date(2025, 12, 31)), (date(2026, 1, 1), date(2026, 2, 28)), (date(2026, 3, 1), date(2026, 4, 30)),
               (date(2026, 5, 1), date(2026, 6, 30)), (date(2026, 7, 1), date(2026, 8, 31))]
    first = confirmed(db, a.id, user, "1", *periods[0], 118, 140_000)
    second = confirmed(db, a.id, user, "2", *periods[1], 122, 150_000)
    assert first.anomaly_json is None and second.anomaly_json is None, "not enough history: nothing is judged"
    third = confirmed(db, a.id, user, "3", *periods[2], 400, 500_000)          # a leak, but only two earlier bills
    assert third.anomaly_json is None
    fourth = confirmed(db, a.id, user, "4", *periods[3], 125, 152_000)
    assert fourth.anomaly_json["anomalous"] is False and fourth.anomaly_json["count"] == 3
    fifth = confirmed(db, a.id, user, "5", *periods[4], 124, 151_000)
    assert fifth.anomaly_json["anomalous"] is False, "the median ignores the one earlier leak"
    db.commit()
    assert db.scalar(select(func.count()).select_from(m.Outbox)) == 0
    post(client, mail(world["to_a"], files=[("b.pdf", PDF, pdf_of(water_bill(number="663300926", m3="215", total="2,700.00", net="2,288.14", vat="411.86")))]))
    fresh(db)
    sixth = db.scalars(select(m.UtilityBill).order_by(m.UtilityBill.id.desc())).first()
    bills.confirm(db, sixth, person_id=user.person_id)
    db.commit()
    comparison = sixth.anomaly_json
    assert comparison["anomalous"] is True and comparison["by"] == "consumption" and comparison["per_day"] is True and comparison["count"] == 5
    assert "גבוהה ב-" in comparison["sentence"] and "215 מ\"ק" in comparison["sentence"] and "5 החשבונות הקודמים" in comparison["sentence"]
    alerts = [(r.to_phone, (r.payload_json.get("params") or {}).get("text", "")) for r in db.scalars(select(m.Outbox)) if "החציון" in str(r.payload_json)]
    people = {db.get(m.Person, world["committee_a"].person_id).phone_e164, db.get(m.Person, world["admin"].person_id).phone_e164}
    assert {phone for phone, _ in alerts} == people and all("בדיקת נזילה" in text for _, text in alerts)
    assert db.scalar(select(func.count()).select_from(m.Ticket)) == 0
    headers = h(user)
    page = client.get(f"/dashboard/{a.id}/utilities", headers=headers).text
    assert "גבוה מהרגיל" in page and "פתיחת קריאה לבדיקת נזילה" in page and comparison["sentence"].split(":")[0] in page
    opened = client.post(f"/dashboard/{a.id}/utilities/leak-check", data={"bill_id": sixth.id}, headers=headers, follow_redirects=False)
    assert opened.status_code == 303 and "/tickets/" in opened.headers["location"]
    client.post(f"/dashboard/{a.id}/utilities/leak-check", data={"bill_id": sixth.id}, headers=headers, follow_redirects=False)
    fresh(db)
    ticket = db.scalars(select(m.Ticket)).one()
    assert ticket.category == "plumbing" and ticket.building_id == a.id and ticket.status == m.TicketStatus.AWAITING_QUOTES
    assert client.post(f"/dashboard/{world['b'].id}/utilities/leak-check", data={"bill_id": sixth.id}, headers=h(world["committee_b"])).status_code == 404
    from app.intake import service

    history = service.utility_history(db, a.id, "water")
    assert [row["document_number"] for row in history] == ["1", "2", "3", "4", "5", "663300926"] and history[-1]["consumption"] == "215"
    summary = service.utility_summary(db, a.id)
    assert summary[0]["utility"] == "water" and summary[0]["alert"] is True and summary[0]["count"] == 6
    assert service.utility_history(db, world["b"].id) == [] and service.utility_summary(db, world["b"].id) == []


def test_an_amount_far_outside_history_waits_for_a_person_even_with_auto_record(client, db, world, mail_env):
    from app.core.config import reset_settings_cache

    mail_env.setenv("MAIL_BILL_AUTO_RECORD", "true")
    reset_settings_cache()
    for index, month in enumerate((1, 3, 5)):
        confirmed(db, world["a"].id, world["admin"], str(index), date(2026, month, 1), date(2026, month + 1, 28), 120, 150_000)
    db.commit()
    post(client, mail(world["to_a"], files=[("b.pdf", PDF, pdf_of(water_bill(number="99", total="15,000.00", net="12,711.86", vat="2,288.14")))]))
    fresh(db)
    bill = db.scalars(select(m.UtilityBill).order_by(m.UtilityBill.id.desc())).first()
    assert bill.status == "pending_review" and any("רחוק מאוד" in issue for issue in bill.issues_json)
