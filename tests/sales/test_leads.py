"""Package 7, acceptance criterion 2: the lead form creates a row in `leads`, and the price
quote PDF shows the right amount for 12, 24 and 40 apartments (590, 936, 1,560 NIS)."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core import files
from app.core import models as m
from app.dashboard import routes_leads as rl
from tests.conftest import auth_headers, fresh, make_user
from tests.sales.conftest import VALID_LEAD, has_text, pdf_text, quoted_total

EXPECTED = {12: (59_000, "590"), 24: (93_600, "936"), 40: (156_000, "1,560")}


# ---- the price rule ----------------------------------------------------------------------------
@pytest.mark.parametrize("units,agorot", [(2, 59_000), (12, 59_000), (15, 59_000), (16, 62_400), (24, 93_600),
                                          (40, 156_000), (100, 390_000)])
def test_price_rule(units, agorot):
    assert rl.monthly_fee_agorot(units) == agorot


def test_price_rule_is_the_one_the_company_bills_with(db):
    """The quote and the monthly invoice must never disagree (same defaults, same minimum)."""
    from app.billing import company_billing
    from tests.conftest import make_building

    for units in (12, 24, 40):
        building = make_building(db, f"בניין {units}", units=units)
        fee = company_billing.monthly_fee(db, building, "2027-03")
        quote = rl.make_quote(units)
        assert (fee.gross_agorot, fee.vat_agorot) == (quote.monthly_agorot, quote.vat_agorot)
        assert fee.minimum_applied == quote.minimum_applied


def test_quote_comparison_fields():
    quote = rl.make_quote(24, 10_000)
    assert quote.current_monthly_agorot == 240_000 and quote.saving_agorot == 146_400
    assert (quote.market_low_agorot, quote.market_high_agorot) == (192_000, 288_000)
    assert rl.make_quote(24).saving_agorot is None
    assert rl.make_quote(24, 2_000).saving_agorot < 0          # cheaper today: the quote says so


# ---- the quote PDF -----------------------------------------------------------------------------
@pytest.mark.parametrize("units", [12, 24, 40])
def test_quote_pdf_amount(units):
    agorot, shown = EXPECTED[units]
    quote = rl.make_quote(units)
    assert quote.monthly_agorot == agorot
    data = rl.quote_pdf(quote, contact_name="דנה לוי", address="הדקל 12, חולון", number="1")
    assert data.startswith(b"%PDF")
    text = pdf_text(data)
    assert quoted_total(text) == shown, text[:400]
    assert has_text("הצעת מחיר לניהול הבניין", text)
    assert has_text("החודש הראשון חינם", text)
    assert has_text("כולל מע\"מ", text)
    assert has_text("חשבון בנק על שם הבניין", text)
    assert has_text("בהודעה של 30 יום", text)
    assert has_text("מידרג", text)                          # the market range always comes with its source
    assert has_text("מינימום לבניין", text) is (units == 12)


def test_quote_pdf_is_honest_when_the_building_pays_less_today():
    text = pdf_text(rl.quote_pdf(rl.make_quote(24, 2_000)))
    assert has_text("גבוה", text) and not has_text("ההפרש:", text)
    volunteer = pdf_text(rl.quote_pdf(rl.make_quote(24, 0)))
    assert has_text("הוצאה חדשה", volunteer)


def test_quote_html_escapes_user_text():
    html = rl.quote_html(rl.make_quote(24), contact_name="<script>x</script>", address="a & b")
    assert "<script>x" not in html and "&lt;script&gt;" in html and "a &amp; b" in html


# ---- POST /leads -------------------------------------------------------------------------------
@pytest.mark.parametrize("units", [12, 24, 40])
def test_form_creates_lead_and_quote(client, db, units):
    agorot, shown = EXPECTED[units]
    response = client.post("/leads", json={**VALID_LEAD, "units_count": str(units)})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ok"] and body["units"] == units and body["monthly_fee_ils"] == agorot / 100
    assert body["monthly_fee_text"] == f"{shown} ₪"

    fresh(db)
    lead = db.scalar(select(m.Lead))
    assert lead is not None and lead.id == body["lead_id"]
    assert (lead.contact_name, lead.phone, lead.address) == ("דנה לוי", "+972507654321", "הדקל 12, חולון")
    assert (lead.units_count, lead.current_manager, lead.current_fee_agorot) == (units, "חברת ניהול", 10_000)
    assert (lead.status, lead.source) == ("new", "landing")
    assert lead.quote_pdf_path and files.get_storage().exists(lead.quote_pdf_path)

    pdf = client.get(body["quote_url"])
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    text = pdf_text(pdf.content)
    assert quoted_total(text) == shown
    assert has_text("דנה לוי", text)


def test_consent_is_required_and_recorded(client, db):
    refused = client.post("/leads", json={**VALID_LEAD, "consent": False})
    assert refused.status_code == 422 and "consent" in refused.json()["errors"]
    fresh(db)
    assert db.scalar(select(m.Lead)) is None

    accepted = client.post("/leads", json=VALID_LEAD)
    assert accepted.status_code == 201
    fresh(db)
    row = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "lead_consent"))
    assert row is not None and row.entity == "leads" and row.entity_id == accepted.json()["lead_id"]
    assert row.after_json["consent_version"] == rl.CONSENT_VERSION
    assert row.after_json["consent_text"] == rl.CONSENT_TEXT
    assert row.actor == "public:lead-form" and row.ip


def test_invalid_input_writes_nothing(client, db):
    response = client.post("/leads", json={"contact_name": "", "phone": "12", "address": "", "units_count": "הרבה",
                                           "current_manager": "x", "current_fee": "abc", "consent": True})
    assert response.status_code == 422
    assert set(response.json()["errors"]) == {"contact_name", "phone", "address", "units_count", "current_manager",
                                              "current_fee"}
    for units in ("1", "501", "0", "-3", "2.5"):
        assert client.post("/leads", json={**VALID_LEAD, "units_count": units}).status_code == 422
    assert client.post("/leads", content=b"{not json", headers={"content-type": "application/json"}).status_code == 422
    fresh(db)
    assert db.scalar(select(m.Lead)) is None


def test_optional_fields_may_be_empty(client, db):
    data = {"contact_name": "יוסי כהן", "phone": "0521112233", "address": "הרצל 5", "units_count": 16, "consent": "on"}
    response = client.post("/leads", json=data)
    assert response.status_code == 201 and response.json()["monthly_fee_text"] == "624 ₪"
    fresh(db)
    lead = db.scalar(select(m.Lead))
    assert lead.current_manager is None and lead.current_fee_agorot is None and lead.address == "הרצל 5"


def test_plain_html_form_post_works_without_javascript(client, db):
    form = {key: ("1" if value is True else value) for key, value in VALID_LEAD.items()}
    response = client.post("/leads", data={**form, "units_count": "12"})
    assert response.status_code == 201 and response.headers["content-type"].startswith("text/html")
    assert 'dir="rtl"' in response.text and "590 ₪" in response.text and "/quote.pdf?t=" in response.text
    bad = client.post("/leads", data={"contact_name": "x"})
    assert bad.status_code == 422 and "<li>" in bad.text
    fresh(db)
    assert len(db.scalars(select(m.Lead)).all()) == 1


def test_double_submit_keeps_one_lead(client, db):
    first = client.post("/leads", json=VALID_LEAD).json()
    second = client.post("/leads", json=VALID_LEAD).json()
    assert first["lead_id"] == second["lead_id"] and first["quote_url"] == second["quote_url"]
    fresh(db)
    assert len(db.scalars(select(m.Lead)).all()) == 1


def test_honeypot_and_rate_limit(client, db):
    bot = client.post("/leads", json={**VALID_LEAD, "website": "http://spam.example"})
    assert bot.status_code == 200 and bot.json() == {"ok": True}
    fresh(db)
    assert db.scalar(select(m.Lead)) is None

    for index in range(rl.LEADS_PER_ADDRESS_PER_HOUR):
        ok = client.post("/leads", json={**VALID_LEAD, "address": f"הדקל {index + 1}"})
        assert ok.status_code == 201
    blocked = client.post("/leads", json={**VALID_LEAD, "address": "הדקל 99"})
    assert blocked.status_code == 429 and "form" in blocked.json()["errors"]


def test_quote_download_needs_the_token(client):
    body = client.post("/leads", json=VALID_LEAD).json()
    lead_id = body["lead_id"]
    assert client.get(f"/leads/{lead_id}/quote.pdf").status_code == 404
    assert client.get(f"/leads/{lead_id}/quote.pdf?t=" + "0" * 32).status_code == 404
    assert client.get(f"/leads/{lead_id + 1}/quote.pdf?t={rl.quote_token(lead_id)}").status_code == 404
    assert client.get(body["quote_url"]).status_code == 200


def test_lead_is_listed_on_the_owners_screen_data(client, db):
    """The owner's lead screen (package 6) reads the same row and the same stored file."""
    body = client.post("/leads", json=VALID_LEAD).json()
    admin = make_user(db, "admin", None, "מנהל")
    db.commit()
    response = client.get(f"/admin/leads/{body['lead_id']}/quote.pdf", headers=auth_headers(admin))
    assert response.status_code == 200 and response.content.startswith(b"%PDF")


# ---- the landing page as the server serves it ------------------------------------------------------
def test_landing_is_served_with_strict_headers(client):
    assert client.get("/landing", follow_redirects=False).status_code == 308
    page = client.get("/landing/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert '<html lang="he" dir="rtl">' in page.text
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "unsafe-inline" not in policy and "http" not in policy
    for name, kind in (("style.css", "text/css"), ("app.js", "text/javascript"), ("privacy.html", "text/html")):
        response = client.get(f"/landing/{name}")
        assert response.status_code == 200 and response.headers["content-type"].startswith(kind)
    assert client.get("/landing/..%2Findex.html").status_code == 404
    assert client.get("/landing/secret.txt").status_code == 404


def test_landing_uses_the_configured_brand_name(client, monkeypatch):
    from app.core.config import get_settings, reset_settings_cache

    monkeypatch.setenv("BRAND_NAME", "בית טוב")
    reset_settings_cache()
    try:
        assert get_settings().BRAND_NAME == "בית טוב"
        page = client.get("/landing/").text
        assert "בית טוב" in page and rl.WORKING_BRAND not in page
        assert "בית טוב" in rl.quote_html(rl.make_quote(24))
    finally:
        monkeypatch.undo()
        reset_settings_cache()


def test_command_line_writes_a_quote(tmp_path, capsys):
    out = tmp_path / "quote.pdf"
    assert rl.main(["--units", "40", "--out", str(out), "--current-fee", "100", "--address", "הדקל 12"]) == 0
    assert "1,560 ₪" in capsys.readouterr().out
    assert quoted_total(pdf_text(out.read_bytes())) == "1,560"
