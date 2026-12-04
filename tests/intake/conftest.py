"""Fixtures of the e-mail intake tests. Every bill here is SYNTHETIC (tests/intake/fixtures/README.md)."""
from __future__ import annotations

import base64
import html
from pathlib import Path

import pytest

from app.core import models as m
from app.core.config import reset_settings_cache
from app.intake import trust
from tests.conftest import make_building, make_user

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DOMAIN = "in.example.test"
SUPPLIER = "bills@water.example.test"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def pdf_of(text: str) -> bytes:
    """A real PDF with a text layer, one paragraph per line (WeasyPrint, as the product itself makes PDFs)."""
    from app.core.documents import html_to_pdf

    return html_to_pdf("".join(f"<p>{html.escape(line)}</p>" for line in text.splitlines() if line.strip()), "synthetic")


def water_bill(number: str = "663300917", start: str = "01.09.2026", end: str = "31.10.2026", m3: str = "120.5",
               net: str = "1,271.19", vat: str = "228.81", total: str = "1,500.00", extra: str = "") -> str:
    return "\n".join([
        "דוגמה סינתטית לבדיקות - אינה חשבון אמיתי", 'תאגיד המים והביוב "מי הדוגמה" בע"מ', "חשבון תקופתי למים ולביוב",
        "מספר מד המים: 18-553201", f"מס' חשבון תקופתי: {number}", f"תקופת החיוב: {start} - {end}",
        f'סה"כ צריכה (מ"ק) {m3}', f'סה"כ לפני מע"מ {net}', f'סכום המע"מ {vat}', f'סה"כ לתשלום {total}', extra])


@pytest.fixture
def mail_env(monkeypatch):
    monkeypatch.setenv("INBOUND_EMAIL_DOMAIN", DOMAIN)
    reset_settings_cache()
    yield monkeypatch
    reset_settings_cache()


@pytest.fixture
def world(db, mail_env):
    """Two buildings with inbound addresses; building A has an approved, known supplier address."""
    a, b = make_building(db, "אלף"), make_building(db, "בית")
    users = {"committee_a": make_user(db, "committee", a, "ועד א"), "committee_b": make_user(db, "committee", b, "ועד ב"),
             "admin": make_user(db, "admin", None, "מנהל"), "owner_a": make_user(db, "owner_viewer", a, "בעלים א")}
    plumber = m.Vendor(name="אינסטלציה בדיקה", trade="plumbing", phone_e164="+972521110001", active=True)
    db.add(plumber)
    db.flush()
    db.add(m.BuildingVendor(building_id=a.id, vendor_id=plumber.id, trade="plumbing", is_default=True))
    address_a, address_b = trust.address_of(db, a.id, create=True), trust.address_of(db, b.id, create=True)
    trust.approve_sender(db, a.id, SUPPLIER, by_person_id=users["admin"].person_id, label="מי הדוגמה", utility="water")
    db.commit()
    return {"a": a, "b": b, "to_a": trust.full_address(address_a), "to_b": trust.full_address(address_b), "plumber": plumber, **users}


def mail(to: str, *, sender: str = SUPPLIER, subject: str = "חשבון תקופתי", text: str = "מצורף החשבון.", files: list | None = None,
         spf: str | None = "pass", dkim: str | None = "pass", message_id: str | None = None, envelope: str | None = None) -> dict:
    body = {"recipient": to, "from": sender, "sender": envelope or sender, "subject": subject, "text": text,
            "attachments": [{"filename": name, "content_type": ctype, "content_base64": base64.b64encode(data).decode()}
                            for name, ctype, data in (files or [])]}
    if spf:
        body["spf"] = spf
    if dkim:
        body["dkim"] = dkim
    if message_id:
        body["message_id"] = message_id
    return body


def post(client, body: dict):
    return client.post("/webhooks/inbound-email", json=body)
