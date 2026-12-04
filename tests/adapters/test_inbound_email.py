"""The inbound e-mail webhook with the REAL adapter (Mailgun), against fixtures written from
Mailgun's public documentation (tests/adapters/fixtures/mailgun/). No socket is opened and
Mailgun was never called: "passes" means "consistent with the documentation as I read it"."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.adapters import factory
from app.adapters.base import InboundEmailProvider
from app.adapters.mailgun_inbound import MailgunInboundEmail, parse_headers, signature
from app.adapters.mock_inbound_email import MockInboundEmail
from app.core import models as m
from app.core import timeutil
from app.core.config import reset_settings_cache
from app.intake import trust
from tests.conftest import fresh, make_building, make_user

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "mailgun"
KEY = "test-mailgun-signing-key"                    # an obviously fake value
DOMAIN = "in.example.test"
SUPPLIER = "bills@water.example.test"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def signed(fields: dict, key: str = KEY, timestamp: int | None = None, token: str = "t" * 50) -> dict:
    stamp = str(timestamp if timestamp is not None else int(timeutil.utcnow().timestamp()))
    return {**fields, "timestamp": stamp, "token": token, "signature": signature(key, stamp, token)}


@pytest.fixture
def live(db, monkeypatch):
    """Live mode with the real adapter, a building with an address and one approved supplier."""
    for name, value in {"PROVIDER_MODE": "live", "INBOUND_EMAIL_DOMAIN": DOMAIN, "INBOUND_EMAIL_SIGNING_KEY": KEY}.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    factory.reset()
    building = make_building(db, "אלף")
    admin = make_user(db, "admin", None, "מנהל")
    address = trust.address_of(db, building.id, create=True)
    trust.approve_sender(db, building.id, SUPPLIER, by_person_id=admin.person_id, label="מי הדוגמה", utility="water")
    db.commit()
    yield {"building": building, "to": trust.full_address(address)}
    reset_settings_cache()
    factory.reset()


def bill_pdf() -> bytes:
    from tests.intake.conftest import pdf_of, water_bill

    return pdf_of(water_bill())


def test_both_providers_implement_the_interface_and_the_signature_is_the_documented_one():
    assert isinstance(MailgunInboundEmail(), InboundEmailProvider) and isinstance(MockInboundEmail(), InboundEmailProvider)
    assert isinstance(factory.get_inbound_email(), MockInboundEmail)
    # the documentation: hex(HMAC-SHA256(signing key, timestamp + token))
    assert signature("k", "1700000000", "abc") == hmac.new(b"k", b"1700000000abc", hashlib.sha256).hexdigest()


def test_the_documented_fields_are_decoded(live):
    fields = fixture("forward_with_attachment.json")["fields"]
    email = MailgunInboundEmail().parse_webhook({**fields, "recipient": live["to"]}, [])
    assert email.recipient == live["to"] and email.envelope_sender == "bounce+7f3a@water.example.test"
    assert email.from_header == "מי הדוגמה <bills@water.example.test>" and email.subject == "חשבון תקופתי"
    assert email.provider_message_id == "<20261204.663300917@water.example.test>" and "מצורף" in email.text
    assert (email.spf, email.dkim) == ("pass", "pass")
    assert parse_headers('{"From": "a@b.example"}') == [("From", "a@b.example")] and parse_headers("not json") == []
    several = MailgunInboundEmail().parse_webhook({**fields, "recipient": f"office@other.example, {live['to']}"}, [])
    assert several.recipient == live["to"], "the recipient at our own domain is the one that counts"
    plain = MailgunInboundEmail().parse_webhook({"recipient": live["to"], "from": "a@b.example", "body-plain": "x", "token": "tok"}, [])
    assert plain.provider_message_id.startswith("mailgun-") and (plain.spf, plain.dkim) == (None, None)
    standard = MailgunInboundEmail().parse_webhook({"recipient": live["to"], "message-headers": json.dumps(
        [["Authentication-Results", "mx.example; spf=fail smtp.mailfrom=x; dkim=pass header.d=y"]])}, [])
    assert (standard.spf, standard.dkim) == ("fail", "pass")


def test_a_signed_delivery_with_an_attachment_becomes_a_bill(client, db, live):
    fields = signed({**fixture("forward_with_attachment.json")["fields"], "recipient": live["to"]})
    response = client.post("/webhooks/inbound-email", data=fields, files={"attachment-1": ("bill.pdf", bill_pdf(), "application/pdf")})
    assert response.status_code == 200 and response.json()["message_status"] == "needs_review"
    fresh(db)
    bill = db.scalars(select(m.UtilityBill)).one()
    assert (bill.building_id, bill.amount_agorot, bill.document_number) == (live["building"].id, 150_000, "663300917")
    again = client.post("/webhooks/inbound-email", data=fields, files={"attachment-1": ("bill.pdf", bill_pdf(), "application/pdf")})
    assert again.status_code == 200 and again.json() == {"status": "ok", "duplicate": True}, "the same signed token is never taken twice"
    retry = signed({**fixture("forward_with_attachment.json")["fields"], "recipient": live["to"]}, token="u" * 50)
    assert client.post("/webhooks/inbound-email", data=retry, files={"attachment-1": ("bill.pdf", bill_pdf(), "application/pdf")}).json()["duplicate"] is True
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.MailMessage)) == 1 and db.scalar(select(func.count()).select_from(m.UtilityBill)) == 1


@pytest.mark.parametrize("case", ["wrong_key", "no_signature", "tampered_token", "old_timestamp", "json_body", "empty"])
def test_anything_not_signed_by_the_provider_gets_401_and_nothing_is_stored(client, db, live, case):
    base = {**fixture("forward_with_attachment.json")["fields"], "recipient": live["to"]}
    now = int(timeutil.utcnow().timestamp())
    if case == "wrong_key":
        response = client.post("/webhooks/inbound-email", data=signed(base, key="another-key"))
    elif case == "no_signature":
        response = client.post("/webhooks/inbound-email", data=base)
    elif case == "tampered_token":
        response = client.post("/webhooks/inbound-email", data={**signed(base), "token": "x" * 50})
    elif case == "old_timestamp":
        response = client.post("/webhooks/inbound-email", data=signed(base, timestamp=now - 10 * 3600))
    elif case == "json_body":
        response = client.post("/webhooks/inbound-email", json={**signed(base)})
    else:
        response = client.post("/webhooks/inbound-email", content=b"")
    assert response.status_code == 401, case
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.MailMessage)) == 0 and db.scalar(select(func.count()).select_from(m.Job)) == 0


def test_a_signed_delivery_within_the_retry_window_is_accepted_and_one_for_an_unknown_address_is_406(client, db, live):
    base = {**fixture("forward_with_attachment.json")["fields"], "recipient": live["to"]}
    eight_hours = int(timeutil.utcnow().timestamp()) - 8 * 3600
    assert client.post("/webhooks/inbound-email", data=signed(base, timestamp=eight_hours)).status_code == 200
    unknown = signed({**base, "recipient": f"aaaaaaaaaaaaaaaaaaaa@{DOMAIN}"}, token="v" * 50)
    assert client.post("/webhooks/inbound-email", data=unknown).status_code == 406, "Mailgun does not retry a 406"
    assert client.post("/webhooks/inbound-email", data=signed({"from": "a@b.example"}, token="w" * 50)).status_code == 406


def test_the_provider_reporting_a_failed_check_quarantines_the_message(client, db, live):
    fields = fixture("forward_forged_sender.json")["fields"]
    response = client.post("/webhooks/inbound-email", data=signed({**fields, "recipient": live["to"]}),
                           files={"attachment-1": ("bill.pdf", bill_pdf(), "application/pdf")})
    assert response.status_code == 200 and response.json()["message_status"] == "quarantined"
    fresh(db)
    message = db.scalars(select(m.MailMessage)).one()
    assert message.auth_json == {"spf": "fail", "dkim": "fail"} and "ייתכן זיוף" in message.reason
    assert db.scalar(select(func.count()).select_from(m.UtilityBill)) == 0


def test_live_mode_without_a_signing_key_answers_503_and_mock_mode_checks_its_own_secret(client, db, live, monkeypatch):
    monkeypatch.setenv("INBOUND_EMAIL_SIGNING_KEY", "")
    reset_settings_cache()
    assert client.post("/webhooks/inbound-email", data={"recipient": live["to"]}).status_code == 503
    monkeypatch.setenv("PROVIDER_MODE", "mock")
    monkeypatch.setenv("INBOUND_EMAIL_WEBHOOK_SECRET", "mock-secret")
    reset_settings_cache()
    factory.reset()
    body = json.dumps({"recipient": live["to"], "from": SUPPLIER, "sender": SUPPLIER, "subject": "x", "text": "y"}).encode()
    assert client.post("/webhooks/inbound-email", content=body, headers={"content-type": "application/json"}).status_code == 401
    good = hmac.new(b"mock-secret", body, hashlib.sha256).hexdigest()
    assert client.post("/webhooks/inbound-email", content=body, headers={"content-type": "application/json", "x-signature": good}).status_code == 200
    assert client.post("/webhooks/inbound-email", content=b"[1]", headers={"x-signature": hmac.new(b"mock-secret", b"[1]", hashlib.sha256).hexdigest()}).status_code == 400
