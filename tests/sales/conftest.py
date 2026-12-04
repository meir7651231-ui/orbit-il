"""Helpers of the sales-kit tests (package 7)."""
from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.dashboard import routes_leads

REPO = Path(__file__).resolve().parents[2]
SALES = REPO / "07-sales"
LANDING = SALES / "landing"
MATERIALS = ["pricing.md", "pitch-deck.md", "pitch-script.md", "flyer.md", "onboarding-kit.md", "faq.md",
             "demo-script.md", "outreach-rules.md"]
LANDING_TEXT_FILES = ["index.html", "privacy.html", "app.js"]

VALID_LEAD = {"contact_name": "דנה לוי", "phone": "050-7654321", "address": "הדקל 12", "city": "חולון",
              "units_count": "24", "current_manager": "company", "current_fee": "100", "consent": True}


@pytest.fixture(autouse=True)
def fresh_lead_limiter():
    routes_leads.lead_limiter.reset()
    yield
    routes_leads.lead_limiter.reset()


def read(name: str) -> str:
    return (SALES / name).read_text(encoding="utf-8")


def all_texts() -> dict[str, str]:
    """Every customer-facing or owner-facing text of the kit, by file name."""
    texts = {name: read(name) for name in MATERIALS}
    texts.update({f"landing/{name}": (LANDING / name).read_text(encoding="utf-8") for name in LANDING_TEXT_FILES})
    return texts


def pdf_text(data: bytes) -> str:
    return "".join(page.extract_text() for page in PdfReader(BytesIO(data)).pages)


def has_text(needle: str, haystack: str) -> bool:
    """Is the phrase in text extracted from a PDF? Extraction may give Hebrew in visual (reversed)
    order and moves numbers inside a right-to-left line, so a phrase that mixes Hebrew and digits
    is accepted when each of its words is there."""
    squeezed = re.sub(r"\s+", "", haystack)
    target = re.sub(r"\s+", "", needle)
    if target in squeezed or target[::-1] in squeezed:
        return True
    words = needle.split()
    return any(ch.isdigit() for ch in needle) and all(w in squeezed or w[::-1] in squeezed for w in words)


def quoted_total(text: str) -> str:
    """The monthly total printed in the box at the top of a quote PDF ('936 ₪ לחודש, כולל מע"מ').
    Text extraction keeps the line but may move the number to its end."""
    for line in text.splitlines():
        if 'לחודש, כולל מע"מ' in line:
            numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", line)
            assert len(numbers) == 1, line
            return numbers[0]
    raise AssertionError("the quote has no total line")
