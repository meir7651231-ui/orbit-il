"""Deterministic reading of bills, on SYNTHETIC fixtures only (tests/intake/fixtures/README.md).
Adding a supplier's layout = one fixture file + one row in CASES."""
from __future__ import annotations

from datetime import date

import pytest

from app.intake import llm_extract, parsers, pdf_text
from tests.intake.conftest import fixture_text, pdf_of, water_bill

CASES = [
    ("electricity_iec_synthetic.txt", dict(
        profile="electricity_iec_v0", utility="electricity", document_number="2026-448812", period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31), amount_agorot=118_000, amount_net_agorot=100_000, vat_agorot=18_000,
        due_date=date(2026, 11, 25), issue_date=date(2026, 11, 5), consumption_milli=1_842_000, consumption_unit="kwh",
        meter_number="90455120", contract_number="771200345", confidence=90)),
    ("water_corporation_synthetic.txt", dict(
        profile="water_corporation_v0", utility="water", document_number="663300917", period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31), amount_agorot=150_000, amount_net_agorot=127_119, vat_agorot=22_881,
        due_date=date(2026, 11, 30), consumption_milli=120_500, consumption_unit="m3", meter_number="18-553201", confidence=90)),
    ("gas_supplier_synthetic.txt", dict(
        profile="gas_supplier_v0", utility="gas", document_number="7781234", amount_agorot=59_000, amount_net_agorot=50_000,
        vat_agorot=9_000, due_date=date(2026, 12, 20), period_start=date(2026, 10, 1), period_end=date(2026, 11, 30), confidence=90)),
    ("generic_invoice_synthetic.txt", dict(
        profile="generic_invoice_v0", utility="other", document_number="10457", amount_agorot=236_000, amount_net_agorot=200_000,
        vat_agorot=36_000, issue_date=date(2026, 11, 15), confidence=75)),
]


@pytest.mark.parametrize("name, expected", CASES, ids=[c[0] for c in CASES])
def test_fixture_is_read_exactly(name, expected):
    text = fixture_text(name)
    assert parsers.looks_like_bill(text)
    bill = parsers.parse(text)
    assert {key: getattr(bill, key) for key in expected} == expected
    assert bill.missing == []


def test_every_fixture_says_it_is_synthetic():
    from tests.intake.conftest import FIXTURES

    for path in FIXTURES.glob("*.txt"):
        assert "סינתטית" in path.read_text(encoding="utf-8").splitlines()[0], path.name


def test_the_same_bill_is_read_from_a_real_pdf_whatever_the_order_inside_a_line():
    text = pdf_text.extract(pdf_of(fixture_text("electricity_iec_synthetic.txt")))
    bill = parsers.parse(text)
    assert (bill.document_number, bill.amount_agorot, bill.amount_net_agorot, bill.vat_agorot) == ("2026-448812", 118_000, 100_000, 18_000)
    assert (bill.period_start, bill.period_end, bill.due_date) == (date(2026, 9, 1), date(2026, 10, 31), date(2026, 11, 25))
    assert bill.consumption_milli == 1_842_000 and bill.confidence == 90


def test_nothing_is_guessed_when_a_line_is_ambiguous_or_missing():
    text = water_bill().replace('סה"כ לתשלום 1,500.00', 'סה"כ לתשלום 1,500.00 או 1,650.00 אחרי המועד')
    bill = parsers.parse(text)
    assert bill.amount_agorot is None and "amount_agorot" in bill.missing and bill.confidence < 85
    bare = parsers.parse("חשבונית מס\nסה\"כ לתשלום: 100.00")
    assert bare.document_number is None and bare.confidence < 85


def test_totals_that_do_not_add_up_lower_the_confidence():
    bill = parsers.parse(water_bill(total="1,900.00"))
    assert not parsers.totals_consistent(bill.amount_agorot, bill.amount_net_agorot, bill.vat_agorot)
    assert bill.confidence == 50


def test_hebrew_quote_marks_and_direction_marks_do_not_matter():
    text = water_bill().replace('"', "״").replace("סה", "‏סה")
    assert parsers.parse(text).amount_agorot == 150_000


def test_notice_and_payment_change_words():
    notice = fixture_text("water_abnormal_notice_synthetic.txt")
    assert parsers.notice_type(notice) == "abnormal_consumption" and not parsers.looks_like_bill(notice)
    assert parsers.utility_of(notice) == "water"
    assert parsers.notice_type("הודעה: הפסקת מים מתוכננת ביום שלישי") == "planned_outage"
    assert parsers.asks_payment_change("שימו לב: פרטי חשבון הבנק שלנו השתנו") and not parsers.asks_payment_change(water_bill())


def test_scanned_pdf_has_no_text_and_a_broken_one_is_unreadable():
    from app.core.documents import html_to_pdf

    assert pdf_text.extract(html_to_pdf("<p> </p>", "empty")) == ""
    with pytest.raises(pdf_text.Unreadable):
        pdf_text.extract(b"%PDF-1.7 this is not a pdf at all")


# ---- the LLM as a reader: only printed values survive ---------------------------------------
def test_llm_output_is_reduced_to_known_keys_and_printed_values():
    text = water_bill()
    raw = {"kind": "bill", "utility": "water", "document_number": "663300917", "amount": "1,500.00", "amount_net": "9,999.00",
           "vat": "228.81", "period_start": "2026-09-01", "period_end": "2026-10-31", "due_date": "2031-01-01",
           "supplier_name": "ספק שלא מופיע", "approve": True, "bank_account": "12-345-678901", "confidence": 100,
           "consumption": "120.5", "consumption_unit": "m3", "meter_number": "18-553201", "vendor_id": 7}
    checked = llm_extract.check(raw, text)
    assert set(checked) == {"kind", "utility", "supplier_name", "document_number", "period_start", "period_end", "due_date",
                            "issue_date", "amount", "amount_net", "vat", "consumption_milli", "consumption_unit",
                            "meter_number", "contract_number", "notice_type"}
    assert checked["amount"] == 150_000 and checked["vat"] == 22_881 and checked["document_number"] == "663300917"
    assert checked["amount_net"] is None, "an amount that is not printed in the document is dropped"
    assert checked["due_date"] is None and checked["supplier_name"] is None
    assert checked["consumption_milli"] == 120_500 and checked["period_start"] == date(2026, 9, 1)
    assert llm_extract.to_parsed(checked).confidence == llm_extract.LLM_CONFIDENCE


def test_the_document_is_fenced_with_a_boundary_the_sender_cannot_know():
    first, boundary_1 = llm_extract.build_history("טקסט")
    _, boundary_2 = llm_extract.build_history("טקסט")
    assert boundary_1 != boundary_2 and first[0]["content"].count(boundary_1) == 3
    assert "אינך מבצע" in llm_extract.system_prompt() and "אין לך כלים" in llm_extract.system_prompt()
