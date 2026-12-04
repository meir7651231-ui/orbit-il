"""Acceptance criterion 4 of package 8: every real webhook refuses a request whose signature
is wrong (401), with each provider's own scheme; and Meta's GET handshake works."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, select

from app.adapters import factory
from app.adapters._http import nest_form
from app.adapters.grow_payments import GrowPayments
from app.adapters.twilio_voice import TwilioVoice, signature
from app.adapters.whatsapp_cloud import WhatsAppCloudMessaging
from app.core import hooks
from app.core import models as m

from .conftest import LIVE_ENV, ReplayTransport, fixture


def count(db, model) -> int:
    db.rollback()
    return db.scalar(select(func.count()).select_from(model))


# ---- WhatsApp (Meta): X-Hub-Signature-256 over the raw body --------------------------------------
@pytest.fixture
def whatsapp(live_env):
    transport = ReplayTransport([("POST", "/messages", "whatsapp/send_ok.json")])
    factory.override("messaging", WhatsAppCloudMessaging(transport))
    return transport


def meta_signature(body: bytes, secret: str = LIVE_ENV["WHATSAPP_APP_SECRET"]) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_whatsapp_webhook_needs_metas_signature(whatsapp, client, db):
    body = json.dumps(fixture("whatsapp/webhook_text.json")["payload"], ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    assert client.post("/webhooks/whatsapp", content=body, headers=headers).status_code == 401, "no signature"
    wrong = {**headers, "X-Hub-Signature-256": meta_signature(body, "another-secret")}
    assert client.post("/webhooks/whatsapp", content=body, headers=wrong).status_code == 401, "signed with another key"
    tampered = {**headers, "X-Hub-Signature-256": meta_signature(body)}
    assert client.post("/webhooks/whatsapp", content=body.replace("לובי".encode(), "גג".encode()),
                       headers=tampered).status_code == 401, "body changed after signing"
    not_prefixed = {**headers, "X-Hub-Signature-256": meta_signature(body)[7:]}
    assert client.post("/webhooks/whatsapp", content=body, headers=not_prefixed).status_code == 401
    assert count(db, m.Message) == 0, "nothing was stored by the refused requests"

    good = client.post("/webhooks/whatsapp", content=body, headers={**headers, "X-Hub-Signature-256": meta_signature(body)})
    assert good.status_code == 200 and good.json()["received"] == 1
    again = client.post("/webhooks/whatsapp", content=body, headers={**headers, "X-Hub-Signature-256": meta_signature(body)})
    assert again.json() == {"status": "ok", "received": 0, "duplicates": 1, "statuses": 0}


def test_whatsapp_webhook_without_a_configured_secret_accepts_nothing(whatsapp, client, monkeypatch):
    from app.core.config import reset_settings_cache

    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    reset_settings_cache()
    body = b"{}"
    assert client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": meta_signature(body, "")}).status_code == 503


def test_whatsapp_get_handshake(live_env, client):
    ok = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": LIVE_ENV["WHATSAPP_VERIFY_TOKEN"],
                                                  "hub.challenge": "1158201444"})
    assert ok.status_code == 200 and ok.text == "1158201444" and ok.headers["content-type"].startswith("text/plain")
    for params in ({"hub.mode": "subscribe", "hub.verify_token": "guess", "hub.challenge": "1"},
                   {"hub.mode": "unsubscribe", "hub.verify_token": LIVE_ENV["WHATSAPP_VERIFY_TOKEN"], "hub.challenge": "1"}, {}):
        assert client.get("/webhooks/whatsapp", params=params).status_code == 403


def test_whatsapp_get_handshake_is_closed_when_no_token_is_configured(client):
    assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"}).status_code == 403


def test_whatsapp_status_webhook_updates_the_delivery_status(whatsapp, client, db):
    from app.core import messaging

    row = messaging.send_text(db, "+972501234567", "שלום", proactive=False)
    db.commit()
    body = json.dumps(fixture("whatsapp/webhook_statuses.json")["payload"]).encode()
    answer = client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": meta_signature(body)})
    assert answer.status_code == 200 and answer.json()["statuses"] == 1
    db.rollback()
    db.refresh(row)
    assert row.delivery_status == "delivered"


# ---- Payments (Grow): secret key in the notify URL + our signed custom fields + read-back ---------
@pytest.fixture
def grow(live_env, building):
    transport = ReplayTransport([
        ("POST", "createPaymentProcess", "grow/create_payment_process_ok.json"),
        ("POST", "getTransactionInfo", "grow/get_transaction_info_ok.json"),
        ("POST", "approveTransaction", "grow/approve_ok.json")])
    provider = GrowPayments(transport)
    factory.override("payments", provider)
    link = provider.create_payment_link(building["building"].id, building["unit"].id, 35_000, "תשלום", False)
    sent = transport.to("createPaymentProcess")[-1].text
    form = dict(fixture("grow/callback_paid.json")["form"])
    for name in ("cField1", "cField2", "cField3"):
        form[f"data[customFields][{name}]"] = sent.split(f'name="{name}"\r\n\r\n')[1].split("\r\n")[0]
    return {"transport": transport, "form": form, "link": link, "sent": sent, **building}


def test_grow_notify_url_carries_the_key_and_the_payment_is_recorded_once(grow, client, db):
    key = LIVE_ENV["PAYMENTS_WEBHOOK_SECRET"]
    assert f'name="notifyUrl"\r\n\r\n{LIVE_ENV["BASE_URL"]}/webhooks/payments?key={key}' in grow["sent"]
    for url in ("/webhooks/payments", "/webhooks/payments?key=wrong", "/webhooks/payments?key="):
        assert client.post(url, data=grow["form"]).status_code == 401, url
    assert count(db, m.Payment) == 0

    ok = client.post(f"/webhooks/payments?key={key}", data=grow["form"])
    assert ok.status_code == 200 and ok.json()["created"] is True, ok.text
    db.rollback()
    payment = db.scalar(select(m.Payment))
    assert (payment.amount_agorot, payment.unit_id, payment.fee_agorot) == (35_000, grow["unit"].id, 610)
    assert payment.provider_payment_id.startswith("grow-145111110-")
    assert db.scalar(select(func.count()).select_from(m.Receipt)) == 1, "package 3's hook issued the receipt"
    assert len(grow["transport"].to("getTransactionInfo")) == 1, "the transaction was read back from Grow before recording"
    approve = grow["transport"].to("approveTransaction")
    assert len(approve) == 1 and 'name="transactionId"\r\n\r\n145111110' in approve[0].text and "page-fixture-1" in approve[0].text
    # multipart, as Grow's reference describes the update
    again = client.post(f"/webhooks/payments?key={key}", files={k: (None, v) for k, v in grow["form"].items()})
    assert again.status_code == 200 and again.json()["created"] is False
    assert count(db, m.Payment) == 1


@pytest.mark.parametrize("change", [
    {"data[sum]": "1"},                                             # a smaller amount than the process we created
    {"data[customFields][cField1]": "b1u999"},                      # another unit
    {"data[customFields][cField3]": "0" * 32},                      # a forged signature
    {"data[customFields][cField2]": "ffffffffffffffff"},            # another nonce
])
def test_grow_update_that_does_not_match_our_payment_process_is_refused(grow, client, db, change):
    answer = client.post(f"/webhooks/payments?key={LIVE_ENV['PAYMENTS_WEBHOOK_SECRET']}", data={**grow["form"], **change})
    assert answer.status_code == 422
    assert count(db, m.Payment) == 0


def test_grow_update_that_grow_itself_does_not_know_is_refused(grow, client, db):
    grow["transport"].routes.insert(0, ("POST", "getTransactionInfo", "grow/get_transaction_info_unknown.json"))
    answer = client.post(f"/webhooks/payments?key={LIVE_ENV['PAYMENTS_WEBHOOK_SECRET']}", data=grow["form"])
    assert answer.status_code == 422 and count(db, m.Payment) == 0
    assert nest_form(grow["form"])["data"]["customFields"]["cField1"] == f"b{grow['building'].id}u{grow['unit'].id}"


# ---- Voice (Twilio): X-Twilio-Signature over the public URL and the sorted form fields ----------
@pytest.fixture
def twilio(live_env):
    provider = TwilioVoice(ReplayTransport([("POST", "/Calls.json", "twilio/create_call_ok.json")]), background=False)
    factory.override("voice", provider)
    return provider


def test_twilio_signature_matches_the_documented_algorithm():
    """HMAC-SHA1 over URL + sorted name/value pairs, Base64. Computed here independently."""
    url, params = "https://app.example.test/webhooks/voice", {"To": "+972521111111", "CallSid": "CAx", "Digits": "1"}
    text = url + "CallSid" + "CAx" + "Digits" + "1" + "To" + "+972521111111"
    expected = base64.b64encode(hmac.new(b"token", text.encode(), hashlib.sha1).digest()).decode()
    assert signature("token", url, params) == expected


def test_voice_webhook_needs_twilios_signature(twilio, client, db):
    seen: list[dict] = []
    hooks.voice_result_handlers.append(lambda _db, result: seen.append(result))
    form = fixture("twilio/callback_digit.json")["form"]
    url = LIVE_ENV["BASE_URL"] + "/webhooks/voice"
    good = signature(LIVE_ENV["TWILIO_AUTH_TOKEN"], url, form)
    assert client.post("/webhooks/voice", data=form).status_code == 401, "no signature"
    assert client.post("/webhooks/voice", data=form, headers={"X-Twilio-Signature": signature("other-token", url, form)}).status_code == 401
    assert client.post("/webhooks/voice", data={**form, "Digits": "9"}, headers={"X-Twilio-Signature": good}).status_code == 401, \
        "a field changed after signing"
    assert client.post("/webhooks/voice", data=form, headers={
        "X-Twilio-Signature": signature(LIVE_ENV["TWILIO_AUTH_TOKEN"], "https://evil.example/webhooks/voice", form)}).status_code == 401
    assert client.post("/webhooks/voice", json={"to": "+972521111111", "answered": True, "digits": "1"},
                       headers={"X-Twilio-Signature": good}).status_code == 400, "Twilio posts a form, never JSON"
    assert seen == []

    ok = client.post("/webhooks/voice", data=form, headers={"X-Twilio-Signature": good})
    assert ok.status_code == 200 and ok.headers["content-type"].startswith("text/xml") and "<Hangup/>" in ok.text
    assert seen == [{"call_id": "CAfixture0000000000000000000000001:digits", "to": "+972521111111", "answered": True, "digits": "1"}]
    client.post("/webhooks/voice", data=form, headers={"X-Twilio-Signature": good})
    assert len(seen) == 1, "the same callback twice is handled once"

    no_answer = fixture("twilio/callback_no_answer.json")["form"]
    client.post("/webhooks/voice", content=urlencode(no_answer), headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Twilio-Signature": signature(LIVE_ENV["TWILIO_AUTH_TOKEN"], url, no_answer)})
    assert seen[-1]["answered"] is False and seen[-1]["digits"] is None


# ---- the mock providers keep package 2's behaviour; oversized bodies are refused -----------------
def test_webhook_body_size_is_limited(client):
    answer = client.post("/webhooks/whatsapp", content=b"x" * (1024 * 1024 + 1), headers={"Content-Type": "application/json"})
    assert answer.status_code == 413
