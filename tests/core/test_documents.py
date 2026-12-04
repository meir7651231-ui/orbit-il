"""Filling the legal templates of 01-legal/ by fields.json and producing PDFs."""
from __future__ import annotations

import subprocess
import sys
from datetime import date, datetime, timedelta
from io import BytesIO

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from app.core import documents, timeutil
from app.core import models as m
from tests.conftest import REPO, make_building


def reversed_or_plain(needle: str, haystack: str) -> bool:
    """PDF text extraction may return Hebrew in visual (reversed) order."""
    squeezed = haystack.replace(" ", "").replace("\n", "")
    target = needle.replace(" ", "")
    return target in squeezed or target[::-1] in squeezed


@pytest.fixture
def full(db):
    """A building with every kind of row a legal document can refer to."""
    building = make_building(db, "הדקל", units=3, late_interest_basis=None, start_date=date(2027, 1, 1),
                             free_until=date(2027, 1, 31))
    building.address, building.city = "הדקל 12", "רעננה"
    units = building.units
    owner = units[0].unit_persons[0].person
    owner.full_name = "דנה לוי"
    tenant = m.Person(full_name="טל שוכר", phone_e164="+972521234567")
    db.add(tenant)
    db.flush()
    units[0].unit_persons[0].is_payer = False
    db.add(m.UnitPerson(unit_id=units[0].id, person_id=tenant.id, role="tenant", is_payer=True))
    db.add(m.CommitteeMember(building_id=building.id, person_id=owner.id, role="chair", can_approve=True, is_bank_signatory=True))
    assembly = m.AssemblyResolution(
        building_id=building.id, held_at=datetime(2027, 1, 12, 18, 0), subject="התקשרות עם חברת ניהול",
        votes_for_units_json=[{"unit_id": units[0].id, "present": "self", "vote": "for"},
                              {"unit_id": units[1].id, "present": "proxy", "vote": "for"}],
        share_for_pct=66.67, required_pct=66.67, passed=True)
    db.add(assembly)
    db.flush()
    db.add_all([
        m.Agreement(building_id=building.id, type="management", version="1.0", signed_by_person_id=owner.id,
                    signed_at=datetime(2027, 1, 14, 10, 0), assembly_resolution_id=assembly.id),
        m.Agreement(building_id=None, type="privacy_notice_version", version="2.1"),
        m.Agreement(building_id=None, type="vendor_terms", version="1.3"),
    ])
    charges = [m.Charge(building_id=building.id, unit_id=units[0].id, period=period, amount_agorot=35_000, status=status)
               for period, status in (("2027-01", "partial"), ("2027-02", "open"), ("2027-03", "paid"))]
    interest = m.Charge(building_id=building.id, unit_id=units[0].id, period="2027-02", type="interest", amount_agorot=1_250)
    db.add_all(charges + [interest])
    payment = m.Payment(building_id=building.id, unit_id=units[0].id, amount_agorot=10_000, method="bit", source="manual")
    db.add(payment)
    db.flush()
    db.add(m.PaymentAllocation(payment_id=payment.id, charge_id=charges[0].id, amount_agorot=10_000))
    case = m.DebtCase(building_id=building.id, unit_id=units[0].id, stage="warning_letter", total_agorot=60_000)
    db.add(case)
    db.flush()
    action = m.DebtAction(debt_case_id=case.id, stage="warning_letter", at=datetime(2027, 3, 2, 9, 0), approved_by_person_id=owner.id)
    vendor = m.Vendor(name="אינסטלציה מהירה", trade="plumbing", phone_e164="+972501234999", license_number="L-1",
                      license_expiry=date(2027, 12, 31), insurance_expiry=date(2027, 6, 30), night_callout_agorot=40_000)
    db.add_all([action, vendor])
    db.commit()
    return {"building": building, "unit": units[0], "charge": charges[1], "case": case, "action": action,
            "vendor": vendor, "assembly": assembly, "owner": owner, "tenant": tenant}


def context_for(db, full, **kwargs):
    return documents.build_context(
        db, full["building"].id, unit_id=full["unit"].id, charge_id=full["charge"].id, debt_case_id=full["case"].id,
        debt_action_id=full["action"].id, vendor_id=full["vendor"].id,
        extra={"payment_link": "http://testserver/mock/pay/abc"}, **kwargs)


def test_every_field_of_fields_json_gets_a_value(db, full):
    context = context_for(db, full)
    missing = sorted(set(documents.load_fields()) - set(context))
    assert missing == [], f"fields with no value: {missing}"
    assert len(documents.load_fields()) == 58


def test_field_formats(db, full):
    with timeutil.frozen_time(datetime(2027, 3, 5, 12, 0)):
        c = context_for(db, full)
    assert c["brand_name"] == "ועדי" and c["privacy_notice_url"].startswith("http")
    assert c["today_date"] == "5.3.2027"
    assert c["instant_limit"] == "500" and c["quotes_limit"] == "3,000" and c["emergency_limit"] == "1,500"
    assert c["fee_per_unit"] == "39" and c["min_fee"] == "590"
    assert c["monthly_management_fee"] == "590", "3 units x 39 is below the 590 minimum"
    assert c["bylaws_type"] == "תקנון מצוי" and c["fee_method"] == "סכום קבוע לכל דירה"
    assert c["late_interest_basis"] == "לא נרשם בסיס; לא נדרשות ריבית והוצאות"
    assert c["committee_members_list"] == 'דנה לוי (יו"ר)' and c["committee_chair_name"] == "דנה לוי"
    assert c["bank_signatories_list"] == "דנה לוי" and c["signer_name"] == "דנה לוי"
    assert c["committee_chair_phone"].startswith("050-")
    assert c["owner_name"] == "דנה לוי" and c["recipient_name"] == "טל שוכר"
    assert c["charge_period"] == "פברואר 2027" and c["charge_amount"] == "350" and c["unit_monthly_fee"] == "350"
    assert c["debt_total"] == "600" and c["debt_case_id"] == str(full["case"].id)
    assert c["letter_date"] == "2.3.2027" and c["pay_by_date"] == "16.3.2027", "warning letter + 14 days"
    assert c["assembly_held_at"] == "יום שלישי, 12.1.2027, בשעה 20:00"
    assert c["assembly_share_for_pct"] == "66.67" and c["assembly_passed"] == "ההחלטה התקבלה ברוב הנדרש"
    assert c["agreement_signed_at"] == "14.1.2027" and c["privacy_notice_version"] == "2.1" and c["vendor_terms_version"] == "1.3"
    assert c["vendor_trade"] == "אינסטלציה" and c["vendor_phone"] == "050-1234999" and c["vendor_night_callout"] == "400"
    assert c["start_date"] == "1.1.2027" and c["free_until"] == "31.1.2027"
    assert documents.format_ils(70_050) == "700.50" and documents.format_ils(123_456_700) == "1,234,567"
    assert context_for(db, full, recipient="owner")["recipient_name"] == "דנה לוי"


def test_debt_table_lists_open_charges_and_hides_interest_without_basis(db, full):
    table = context_for(db, full)["debt_table"]
    assert "ינואר 2027" in table and "פברואר 2027" in table and "מרץ 2027" not in table
    assert "| 350 | 100 | 250 |" in table, "partial payment is shown against the charge"
    assert "ריבית" not in table and "**600**" in table
    full["building"].late_interest_basis = "החלטת אסיפה מיום 1.1.2027"
    db.commit()
    table = context_for(db, full)["debt_table"]
    assert "ריבית והוצאות" in table and "**612.50**" in table


def test_votes_table(db, full):
    table = context_for(db, full)["assembly_votes_table"]
    lines = table.splitlines()
    assert len(lines) == 2 + 3 and "33.33%" in lines[2]
    assert "ייפוי כוח" in lines[3] and "בעד" in lines[3] and "לא נכח/ה" in lines[4]


@pytest.mark.parametrize("template,section", [
    ("management-agreement", None), ("assembly-kit", "invitation"), ("assembly-kit", "protocol"),
    ("privacy-notice", "full"), ("data-processing-annex", None), ("debt-letters", "notice"),
    ("debt-letters", "warning_letter"), ("claim-file-checklist", None), ("vendor-terms", None), ("resident-terms", None),
])
def test_every_template_renders_to_pdf_with_no_field_left(db, full, template, section):
    doc = documents.render_pdf(
        db, template, full["building"].id, section=section, unit_id=full["unit"].id, charge_id=full["charge"].id,
        debt_case_id=full["case"].id, debt_action_id=full["action"].id, vendor_id=full["vendor"].id,
        extra={"payment_link": "http://testserver/mock/pay/abc"}, strict=True)
    assert doc.pdf.startswith(b"%PDF") and doc.missing == []
    assert "{{" not in doc.markdown and "}}" not in doc.markdown
    reader = PdfReader(BytesIO(doc.pdf))
    text = "".join(page.extract_text() for page in reader.pages)
    assert len(text) > 200
    fonts = {str(font.get("/BaseFont", "")) for page in reader.pages for font in
             (page["/Resources"]["/Font"][name].get_object() for name in page["/Resources"]["/Font"])}
    assert fonts and all("DocHebrew" in name for name in fonts), f"only the bundled Hebrew font is used, found {fonts}"


def test_warning_letter_content(db, full):
    doc = documents.render_pdf(db, "debt-letters", full["building"].id, section="warning_letter",
                               debt_case_id=full["case"].id, debt_action_id=full["action"].id,
                               extra={"payment_link": "http://testserver/mock/pay/abc"}, save=True, filename="warning.pdf")
    assert "דנה לוי" in doc.markdown and "16.3.2027" in doc.markdown and "הדקל 12" in doc.markdown
    assert "תנאי למשלוח" not in doc.markdown, "instructions to the system are not part of the letter"
    assert "הודעת הוואטסאפ הנלווית" not in doc.markdown and "```" not in doc.markdown
    html = documents.markdown_to_html(doc.markdown)
    assert "<table>" in html and '<ol start="4">' in html, "clause numbers continue after the table"
    assert doc.file_path.startswith(f"buildings/{full['building'].id}/generated/") and doc.file_path.endswith("warning.pdf")
    text = "".join(page.extract_text() for page in PdfReader(BytesIO(doc.pdf)).pages)
    assert reversed_or_plain("דנה לוי", text) and "16.3.2027" in text
    html = documents.html_document("<p>x</p>")
    assert 'dir="rtl"' in html and 'lang="he"' in html


def test_whatsapp_bodies(db, full):
    reminder = documents.render_whatsapp(db, "debt-letters", full["building"].id, section="reminder1",
                                         unit_id=full["unit"].id, charge_id=full["charge"].id,
                                         extra={"payment_link": "http://testserver/mock/pay/abc"})
    assert reminder.startswith("שלום טל שוכר,") and "פברואר 2027" in reminder and "350 ₪" in reminder
    assert "http://testserver/mock/pay/abc" in reminder and "{{" not in reminder
    short = documents.render_whatsapp(db, "privacy-notice", full["building"].id, section="short")
    assert len(short) <= 300 and "ועדי" in short and "הסר" in short


def test_missing_values_strict_and_lenient(db):
    building = make_building(db, "חסר", units=1)
    db.commit()
    with pytest.raises(documents.MissingFieldsError) as error:
        documents.render_pdf(db, "debt-letters", building.id, section="notice", unit_id=building.units[0].id)
    assert "payment_link" in error.value.missing and "debt_case_id" in error.value.missing
    doc = documents.render_pdf(db, "debt-letters", building.id, section="notice", unit_id=building.units[0].id, strict=False)
    assert doc.pdf.startswith(b"%PDF") and "payment_link" in doc.missing and documents.BLANK in doc.markdown


def test_rows_of_another_building_are_rejected(db, full):
    other = make_building(db, "אחר", units=1)
    db.commit()
    with pytest.raises(LookupError):
        documents.build_context(db, other.id, unit_id=full["unit"].id)
    with pytest.raises(LookupError):
        documents.build_context(db, other.id, debt_case_id=full["case"].id)
    with pytest.raises(LookupError):
        documents.build_context(db, other.id, debt_action_id=full["action"].id)
    with pytest.raises(documents.TemplateError):
        documents.load_template("../00-master-plan")


def test_values_cannot_inject_markup(db, full):
    full["owner"].full_name = "<script>alert(1)</script> *דנה* [x](http://evil)"
    db.commit()
    doc = documents.render_pdf(db, "debt-letters", full["building"].id, section="warning_letter",
                               debt_case_id=full["case"].id, extra={"payment_link": "http://testserver/p"})
    html = documents.markdown_to_html(doc.markdown)
    assert "<script>" not in html and "<em>דנה</em>" not in html and 'href="http://evil"' not in html


def test_pdf_uses_the_bundled_font_and_never_the_network(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="weasyprint"):
        pdf = documents.html_to_pdf('<p>שלום עולם ₪</p><img src="https://example.com/logo.png">')
    assert pdf.startswith(b"%PDF")
    messages = " | ".join(record.getMessage() for record in caplog.records)
    assert "example.com" in messages and "disallowed protocol" in messages, "external URLs are refused"
    assert "font-face" not in messages.lower() and "failed to load font" not in messages.lower(), messages
    fetcher = documents._local_only_fetcher()
    fetch = getattr(fetcher, "fetch", fetcher)
    with pytest.raises(ValueError):
        fetch("https://example.com/logo.png")
    for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
        assert (documents.FONT_DIR / name).is_file()


def test_legal_field_check_of_package_1_still_passes():
    result = subprocess.run([sys.executable, str(REPO / "01-legal" / "check_fields.py")], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_pay_by_date_defaults_to_today_plus_14(db, full):
    db.delete(db.scalar(select(m.DebtAction)))
    db.commit()
    with timeutil.frozen_time(datetime(2027, 3, 5, 12, 0)):
        context = documents.build_context(db, full["building"].id, debt_case_id=full["case"].id)
    assert context["pay_by_date"] == (date(2027, 3, 5) + timedelta(days=14)).strftime("%-d.%-m.%Y")
