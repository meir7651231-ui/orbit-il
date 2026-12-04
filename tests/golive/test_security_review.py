"""Package 8, item 9: the fixes of the security review of the public and unauthenticated
routes (08-golive/security-review.md lists every finding; each test here pins one fix)."""
from __future__ import annotations

import logging

from sqlalchemy import func, select

from app.adapters import factory
from app.core import models as m
from app.core.auth import safe_equal
from app.dashboard import routes_leads
from app.dashboard.public_pages import RedactSecretsInAccessLog
from tests.conftest import auth_headers, fresh, make_building, make_user
from tests.sales.conftest import VALID_LEAD


def test_non_ascii_token_is_a_plain_refusal_not_a_server_error(client, db):
    """hmac.compare_digest raises TypeError on a non-ASCII str: a forged token must get 404 / 403, never 500."""
    routes_leads.lead_limiter.reset()
    lead_id = client.post("/leads", json=VALID_LEAD).json()["lead_id"]
    assert client.get(f"/leads/{lead_id}/quote.pdf", params={"t": "אבג"}).status_code == 404
    assert client.get(f"/leads/{lead_id}/quote.pdf", params={"t": "é" * 32}).status_code == 404
    assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "סוד", "hub.challenge": "1"}).status_code == 403
    assert safe_equal("abc", "abc") and not safe_equal("אבג", "abc") and not safe_equal(None, "abc") and safe_equal("סוד", "סוד")


def test_lead_form_refuses_a_huge_body_and_has_a_ceiling_no_address_can_get_around(client, db, monkeypatch):
    routes_leads.lead_limiter.reset()
    huge = {**VALID_LEAD, "contact_name": "א" * 60_000}
    assert client.post("/leads", json=huge).status_code == 413
    assert db.scalar(select(func.count()).select_from(m.Lead)) == 0
    monkeypatch.setattr(routes_leads, "LEADS_PER_HOUR_TOTAL", 3)
    monkeypatch.setattr(routes_leads, "LEADS_PER_ADDRESS_PER_HOUR", 1000)
    codes = [client.post("/leads", json={**VALID_LEAD, "phone": f"050-70000{i:02d}"},
                         headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(5)]
    assert codes == [201, 201, 201, 429, 429]
    routes_leads.lead_limiter.reset()


def test_openapi_and_docs_are_not_served_in_production(monkeypatch):
    from fastapi.testclient import TestClient

    from app.core.config import reset_settings_cache
    from app.main import create_app

    for name, value in {"APP_ENV": "production", "SECRET_KEY": "x" * 40, "ALLOW_MOCK_IN_PRODUCTION": "true",
                        "BASE_URL": "https://app.example.test", "PRIVACY_NOTICE_URL": "https://app.example.test/privacy"}.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    with TestClient(create_app(), base_url="https://app.example.test") as production:
        assert production.get("/openapi.json").status_code == 404 and production.get("/docs").status_code == 404
        health = production.get("/health")
        assert health.status_code == 200 and "max-age=31536000" in health.headers["strict-transport-security"]
        # the demo route that writes as any phone number is the owner's alone in a production demo
        assert production.post("/mock/inbound", json={"from_phone": "+972501234567", "text": "שלום"}).status_code == 403
    reset_settings_cache()


def test_mock_inbound_in_a_production_demo_is_open_to_the_owner(client, db, monkeypatch):
    from app.core.config import reset_settings_cache

    admin = make_user(db, "admin", None, "בעל החברה")
    committee = make_user(db, "committee", make_building(db, "אלף"), "ועד")
    db.commit()
    monkeypatch.setenv("APP_ENV", "production")
    reset_settings_cache()
    body = {"from_phone": "+972559990000", "text": "שלום"}
    assert client.post("/mock/inbound", json=body, headers=auth_headers(committee)).status_code == 403
    assert client.post("/mock/inbound", json=body, headers=auth_headers(admin)).status_code == 200


def test_access_log_never_shows_the_payments_key_or_a_quote_token():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("10.0.0.1:1", "POST", "/webhooks/payments?key=real-secret-value", "1.1", 200), None)
    assert RedactSecretsInAccessLog().filter(record) is True
    line = record.getMessage()
    assert "real-secret-value" not in line and "/webhooks/payments?key=***" in line
    quote = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                              ("10.0.0.1:1", "GET", "/leads/7/quote.pdf?t=0123456789abcdef&x=1", "1.1", 200), None)
    RedactSecretsInAccessLog().filter(quote)
    assert "0123456789abcdef" not in quote.getMessage() and "&x=1" in quote.getMessage()


def test_one_phone_number_cannot_run_up_the_model_bill(db, monkeypatch):
    """Beyond AGENT_MAX_MESSAGES_PER_HOUR the model is not called: a fixed answer and a handoff.
    An emergency is still handled (its check runs before the model)."""
    from app.core import timeutil
    from app.core.config import reset_settings_cache
    from tests.agent.conftest import MONDAY_NOON, PHONES, Chat, build_world

    monkeypatch.setenv("AGENT_MAX_MESSAGES_PER_HOUR", "3")
    reset_settings_cache()
    timeutil.set_clock(lambda: MONDAY_NOON)
    build_world(db)
    db.commit()
    llm = factory.get_llm()
    chat = Chat(db)
    for _ in range(3):
        chat.say(PHONES["owner2"], "מה היתרה שלי?")
    calls_before = len(llm.calls)
    assert calls_before >= 3
    replies = chat.say(PHONES["owner2"], "מה היתרה שלי?")
    assert len(llm.calls) == calls_before, "the fourth message of the hour did not reach the model"
    assert "הרבה הודעות" in replies[0] and "נציג" in replies[0]
    fresh(db)
    assert chat.conversation(PHONES["owner2"]).handoff_status == m.HandoffStatus.PENDING
    emergency = chat.say(PHONES["owner2"], "יש ריח חזק של גז בחדר המדרגות")
    assert any("102" in text or "גז" in text for text in emergency), "an emergency is never rate limited"
    assert db.scalar(select(func.count()).select_from(m.Ticket).where(m.Ticket.urgency == m.TicketUrgency.EMERGENCY)) == 1
    reset_settings_cache()
