"""Shared pieces of the adapter tests: a transport that replays the fixture answers (no
socket is ever opened), settings for live-style runs, and a small seeded building."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.adapters._http import HttpResponse
from app.core import models as m
from app.core.config import reset_settings_cache

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# Obviously fake values: placeholders, not credential look-alikes.
LIVE_ENV = {
    "BASE_URL": "https://app.example.test",
    "WHATSAPP_ACCESS_TOKEN": "test-wa-token", "WHATSAPP_PHONE_NUMBER_ID": "106540352242922",
    "WHATSAPP_APP_SECRET": "test-wa-app-secret", "WHATSAPP_VERIFY_TOKEN": "test-verify-word",
    "PAYMENTS_WEBHOOK_SECRET": "test-payments-key", "GROW_API_BASE": "https://sandbox.meshulam.co.il/api/light/server/1.0",
    "MORNING_API_ID": "test-morning-id", "MORNING_API_SECRET": "test-morning-secret",
    "TWILIO_ACCOUNT_SID": "ACtest", "TWILIO_AUTH_TOKEN": "test-twilio-token", "TWILIO_FROM_NUMBER": "+97233741234",
    "ANTHROPIC_API_KEY": "test-anthropic-key",
}


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def response(name: str) -> HttpResponse:
    data = fixture(name)
    return HttpResponse(status=data["status"], headers={"content-type": "application/json"},
                        body=json.dumps(data["json"], ensure_ascii=False).encode("utf-8"))


@dataclass
class Call:
    method: str
    url: str
    headers: dict
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> dict:
        return json.loads(self.body)


@dataclass
class ReplayTransport:
    """routes: (METHOD, substring of the URL, answer). The answer is a fixture name, an
    HttpResponse, or a list of those (consumed in order; the last one repeats)."""
    routes: list[tuple[str, str, object]]
    calls: list[Call] = field(default_factory=list)

    def request(self, method: str, url: str, *, headers=None, body=None, timeout=15.0) -> HttpResponse:
        self.calls.append(Call(method.upper(), url, dict(headers or {}), body or b""))
        for route_method, part, answer in self.routes:
            if route_method == method.upper() and part in url:
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                return response(answer) if isinstance(answer, str) else answer
        raise AssertionError(f"unexpected request {method} {url}: no network in tests")

    def to(self, part: str) -> list[Call]:
        return [call for call in self.calls if part in call.url]


@pytest.fixture
def live_env(monkeypatch):
    """Settings as in live mode (credentials are placeholders), while PROVIDER_MODE stays mock:
    the real adapters are constructed by the tests and injected with factory.override()."""
    for name, value in LIVE_ENV.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    yield LIVE_ENV
    reset_settings_cache()


@pytest.fixture
def building(db):
    """One building with its own clearing account, one unit, a payer with a standing-charge token."""
    b = m.Building(name="הדקל 12", address="הדקל 12", city="חולון", units_count=1, status=m.BuildingStatus.ACTIVE,
                   bank_name="הבינלאומי", bank_branch="045", bank_account="000123456", gush="100", helka="5",
                   payment_provider_account_ref="user-fixture-1:page-fixture-1")
    db.add(b)
    db.flush()
    unit = m.Unit(building_id=b.id, number="7", floor=2, area_sqm=80.0, monthly_fee_agorot=35_000)
    person = m.Person(full_name="דנה לוי", phone_e164="+972501234567")
    db.add_all([unit, person])
    db.flush()
    db.add(m.UnitPerson(unit_id=unit.id, person_id=person.id, role=m.UnitRole.OWNER, is_payer=True))
    db.add(m.RecurringMandate(unit_id=unit.id, person_id=person.id, provider_token="tok-fixture-1", status=m.MandateStatus.ACTIVE))
    db.commit()
    return {"building": b, "unit": unit, "person": person}
