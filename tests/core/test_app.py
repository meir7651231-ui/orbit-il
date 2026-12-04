"""Health, configuration, phones and the demo seed."""
from __future__ import annotations

import importlib.util
import re

import pytest
from sqlalchemy import func, select

from app.core import models as m
from app.core.config import Settings, get_settings
from app.core.phones import InvalidPhone, format_phone_local, normalize_phone
from app.core.routing import list_routes
from tests.conftest import REPO, fresh


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


def test_required_endpoints_exist(client):
    paths = {path for path, _ in list_routes(client.app)}
    assert {"/health", "/webhooks/whatsapp", "/webhooks/payments", "/webhooks/voice", "/mock/pay/{link_id}",
            "/mock/inbound"} <= paths
    assert client.get("/static/building-template.xlsx").status_code == 200


def test_mock_routes_absent_in_live_mode(monkeypatch):
    from app.core.config import reset_settings_cache
    from app.main import create_app

    monkeypatch.setenv("PROVIDER_MODE", "live")
    reset_settings_cache()
    paths = {path for path, _ in list_routes(create_app())}
    assert not any(path.startswith("/mock") for path in paths) and "/health" in paths


def test_env_example_documents_every_setting_and_loads():
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, re.M))
    assert documented == set(Settings.model_fields), documented ^ set(Settings.model_fields)
    assert "PRIVACY_NOTICE_URL" in documented and "BRAND_NAME" in documented
    loaded = Settings(_env_file=REPO / ".env.example")
    assert loaded.SESSION_TTL_HOURS == 12
    # no real secret in the example file: every credential line is empty
    for name in documented:
        if re.search(r"(TOKEN|SECRET|API_KEY|API_ID|SID|DSN)$", name) and name != "SECRET_KEY":
            assert re.search(rf"^{name}=\s*(#.*)?$", text, re.M), f"{name} must be empty in .env.example"


def test_privacy_notice_url_and_brand_are_settings(monkeypatch):
    from app.core.config import reset_settings_cache

    monkeypatch.setenv("PRIVACY_NOTICE_URL", "https://example.org/privacy")
    monkeypatch.setenv("BRAND_NAME", "בניין+")
    reset_settings_cache()
    assert get_settings().PRIVACY_NOTICE_URL == "https://example.org/privacy" and get_settings().BRAND_NAME == "בניין+"


def test_production_refuses_the_development_secret(monkeypatch):
    # EDITED by package 8 (docs/changes.md): production now also demands a 32-character secret, public
    # https addresses and, in live mode, the provider credentials; the four original checks are kept.
    secret = "a-real-random-value-of-32-chars-xx"
    public = {"BASE_URL": "https://app.example.org", "PRIVACY_NOTICE_URL": "https://app.example.org/privacy"}
    live = dict.fromkeys((name for name, _ in Settings.LIVE_REQUIRED), "configured")
    settings = Settings(APP_ENV="production", SECRET_KEY="dev-only-not-a-secret")
    with pytest.raises(RuntimeError):
        settings.check_production_safety()
    with pytest.raises(RuntimeError, match="mock"):
        Settings(APP_ENV="production", SECRET_KEY=secret, PROVIDER_MODE="mock", **public).check_production_safety()
    Settings(APP_ENV="production", SECRET_KEY=secret, PROVIDER_MODE="live", **public, **live).check_production_safety()
    Settings(APP_ENV="production", SECRET_KEY=secret, ALLOW_MOCK_IN_PRODUCTION=True, **public).check_production_safety()
    Settings(APP_ENV="development").check_production_safety()
    assert Settings(DATABASE_URL="postgres://u:p@h/db").database_url == "postgresql+psycopg://u:p@h/db"


@pytest.mark.parametrize("raw,expected", [
    ("050-1234567", "+972501234567"), ("0501234567", "+972501234567"), ("+972 50 123 4567", "+972501234567"),
    ("972501234567", "+972501234567"), (501234567, "+972501234567"), (501234567.0, "+972501234567"),
    ("03-5551234", "+97235551234"), ("077-1234567", "+972771234567"),
])
def test_phone_normalisation(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "050-12345", "abc", "+1 212 555 1234", "0601234567", "05012345678"])
def test_invalid_phones(raw):
    with pytest.raises(InvalidPhone):
        normalize_phone(raw)


def test_phone_display():
    assert format_phone_local("+972501234567") == "050-1234567" and format_phone_local("+97235551234") == "03-5551234"


def test_seed_demo_building(db):
    spec = importlib.util.spec_from_file_location("seed_demo", REPO / "scripts" / "seed_demo.py")
    seed_demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_demo)
    result = seed_demo.seed()
    fresh(db)

    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(*where))

    building = db.get(m.Building, result["building_id"])
    assert building.name == "הדקל 12" and building.status == m.BuildingStatus.ACTIVE
    assert count(m.Unit, m.Unit.building_id == building.id) == 24
    assert count(m.Person) == 30
    assert count(m.Vendor) == 6
    periods = sorted(set(db.scalars(select(m.Charge.period))))
    assert len(periods) == 3 and count(m.Charge) == 72, "3 months of history"
    assert count(m.Payment) > 60 and count(m.Receipt) == count(m.Payment)
    numbers = sorted(db.scalars(select(m.Receipt.number)))
    assert numbers == list(range(1, len(numbers) + 1)), "receipt numbers run without gaps"
    for payment_id, amount in db.execute(select(m.Payment.id, m.Payment.amount_agorot)):
        allocated = db.scalar(select(func.sum(m.PaymentAllocation.amount_agorot)).where(m.PaymentAllocation.payment_id == payment_id))
        assert allocated == amount
    assert count(m.Expense) >= 15 and count(m.Ticket) == 4 and count(m.DebtCase) == 1
    assert count(m.User, m.User.role == "admin") == 1 and count(m.CommitteeMember) == 3
    assert count(m.AuditLog) > 0
    assert db.scalar(select(m.Person).where(m.Person.phone_e164 == "+972501234567")) is not None
