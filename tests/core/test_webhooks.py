"""Acceptance criterion 4: the same webhook delivered twice creates exactly one record."""
from __future__ import annotations

import hashlib
import hmac
import json

from sqlalchemy import func, select

from app.adapters import factory
from app.adapters.base import make_unit_ref
from app.core import hooks
from app.core import models as m
from app.core.config import reset_settings_cache
from tests.conftest import fresh, make_building


def inbound_count(db) -> int:
    """Inbound messages only: since package 4 the agent answers every inbound message, and
    its reply is logged in `messages` too (direction "out")."""
    return db.scalar(select(func.count()).select_from(m.Message).where(m.Message.direction == m.MessageDirection.IN))


def count(db, model) -> int:
    fresh(db)
    return db.scalar(select(func.count()).select_from(model))


def whatsapp_payload(message_id: str = "wamid.1", phone: str = "+972501112233", text: str = "שלום") -> dict:
    return {"messages": [{"from_phone": phone, "text": text, "provider_message_id": message_id,
                          "received_at": "2027-01-05T10:00:00Z"}]}


def test_whatsapp_webhook_twice_creates_one_message(client, db):
    calls = []
    hooks.on_inbound_message(lambda db_, message, inbound: calls.append(message.id))
    first = client.post("/webhooks/whatsapp", json=whatsapp_payload())
    second = client.post("/webhooks/whatsapp", json=whatsapp_payload())
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["received"] == 1 and second.json() == {"status": "ok", "received": 0, "duplicates": 1, "statuses": 0}
    assert inbound_count(db) == 1
    assert count(db, m.Conversation) == 1
    assert len(calls) == 1, "the inbound hook must run once"


def test_whatsapp_same_message_twice_in_one_payload(client, db):
    payload = whatsapp_payload()
    payload["messages"] *= 2
    assert client.post("/webhooks/whatsapp", json=payload).status_code == 200
    assert inbound_count(db) == 1


def test_whatsapp_identifies_known_person_and_building(client, db):
    building = make_building(db, "זיהוי")
    person = db.scalar(select(m.Person).join(m.UnitPerson).join(m.Unit).where(m.Unit.building_id == building.id))
    db.commit()
    client.post("/webhooks/whatsapp", json=whatsapp_payload(phone=person.phone_e164))
    conversation = db.scalar(select(m.Conversation))
    assert conversation.person_id == person.id and conversation.building_id == building.id


def test_whatsapp_delivery_status_updates_outbox(client, db):
    from app.core import messaging

    row = messaging.send_text(db, "+972501112233", "בדיקה", proactive=False)
    db.commit()
    payload = {"statuses": [{"provider_message_id": row.provider_message_id, "status": "delivered"}]}
    assert client.post("/webhooks/whatsapp", json=payload).status_code == 200
    fresh(db)
    assert db.get(m.Outbox, row.id).delivery_status == "delivered"


def payment_payload(building, unit, payment_id: str = "pay_1", amount: int = 35_000, status: str = "succeeded") -> dict:
    return {"provider_payment_id": payment_id, "unit_ref": make_unit_ref(building.id, unit.id), "amount_agorot": amount,
            "fee_agorot": 610, "method": "card", "token": None, "status": status}


def test_payment_webhook_twice_creates_one_payment(client, db):
    building = make_building(db)
    unit = building.units[0]
    db.commit()
    calls = []
    hooks.on_payment_event(lambda db_, event, payment: calls.append(payment.id))
    first = client.post("/webhooks/payments", json=payment_payload(building, unit))
    second = client.post("/webhooks/payments", json=payment_payload(building, unit))
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["created"] is True and second.json()["created"] is False
    assert first.json()["payment_id"] == second.json()["payment_id"]
    assert count(db, m.Payment) == 1
    payment = db.scalar(select(m.Payment))
    assert (payment.amount_agorot, payment.fee_agorot, payment.source, payment.building_id, payment.unit_id) == \
        (35_000, 610, m.PaymentSource.WEBHOOK, building.id, unit.id)
    assert payment.payer_person_id is not None
    assert len(calls) == 1, "the payment hook must run once"


def test_failed_payment_creates_no_payment_and_hook_runs_once(client, db):
    building = make_building(db)
    db.commit()
    calls = []
    hooks.on_payment_event(lambda db_, event, payment: calls.append((event.status, payment)))
    for _ in range(2):
        response = client.post("/webhooks/payments", json=payment_payload(building, building.units[0], status="failed"))
        assert response.status_code == 200
    assert count(db, m.Payment) == 0
    assert calls == [("failed", None)]


def test_payment_webhook_rejects_unit_of_another_building(client, db):
    a, b = make_building(db, "א"), make_building(db, "ב")
    db.commit()
    payload = payment_payload(a, b.units[0])
    assert client.post("/webhooks/payments", json=payload).status_code == 422
    assert count(db, m.Payment) == 0


def test_hook_failure_rolls_back_the_payment(client, db):
    building = make_building(db)
    db.commit()

    def boom(db_, event, payment):
        raise RuntimeError("handler failed")

    hooks.on_payment_event(boom)
    try:
        client.post("/webhooks/payments", json=payment_payload(building, building.units[0]))
    except RuntimeError:
        pass
    assert count(db, m.Payment) == 0, "a failed handler must not leave a half-processed payment"


def test_signature_required_when_secret_is_configured(client, db, monkeypatch):
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
    reset_settings_cache()
    body = json.dumps(whatsapp_payload()).encode()
    assert client.post("/webhooks/whatsapp", content=body).status_code == 401
    assert client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": good}).status_code == 200
    assert inbound_count(db) == 1


def test_live_mode_without_secret_refuses_webhooks(client, monkeypatch):
    monkeypatch.setenv("PROVIDER_MODE", "live")
    reset_settings_cache()
    assert client.post("/webhooks/payments", json={}).status_code == 503


def test_mock_pay_link_fires_webhook_once(client, db):
    building = make_building(db)
    unit = building.units[0]
    db.commit()
    link = factory.get_payments().create_payment_link(building.id, unit.id, 35_000, "דמי ועד ינואר", True)
    assert link.url == f"http://testserver/mock/pay/{link.id}"
    first = client.get(f"/mock/pay/{link.id}?method=bit&recurring=true")
    second = client.get(f"/mock/pay/{link.id}")
    assert first.status_code == 200 and "התשלום התקבל" in first.text and second.status_code == 200
    assert count(db, m.Payment) == 1
    payment = db.scalar(select(m.Payment))
    assert payment.method == m.PaymentMethod.BIT and payment.provider_payment_id == f"mockpay_{link.id}"


def test_mock_pay_amount_ending_in_13_is_declined(client, db):
    building = make_building(db)
    db.commit()
    link = factory.get_payments().create_payment_link(building.id, building.units[0].id, 35_013, "בדיקת דחייה", False)
    response = client.get(f"/mock/pay/{link.id}")
    assert response.status_code == 402 and "לא אושר" in response.text
    assert count(db, m.Payment) == 0
    assert client.get("/mock/pay/does-not-exist").status_code == 404


def test_mock_inbound_injects_message_idempotently(client, db):
    body = {"from_phone": "0501112233", "text": "יש נזילה בלובי", "provider_message_id": "inj-1"}
    assert client.post("/mock/inbound", json=body).json()["received"] == 1
    assert client.post("/mock/inbound", json=body).json()["duplicates"] == 1
    message = db.scalar(select(m.Message).where(m.Message.direction == m.MessageDirection.IN))
    assert inbound_count(db) == 1 and message.body == "יש נזילה בלובי" and message.direction == m.MessageDirection.IN
    assert db.scalar(select(m.Conversation)).phone_e164 == "+972501112233"


def test_voice_webhook_passes_result_to_hook_once(client):
    results = []
    hooks.on_voice_result(lambda db_, result: results.append(result))
    body = {"call_id": "call-1", "to": "+972501112233", "answered": True, "digits": "1"}
    assert client.post("/webhooks/voice", json=body).json()["duplicate"] is False
    assert client.post("/webhooks/voice", json=body).json()["duplicate"] is True
    assert results == [{"call_id": "call-1", "to": "+972501112233", "answered": True, "digits": "1"}]
    assert client.post("/webhooks/voice", json={}).status_code == 422
