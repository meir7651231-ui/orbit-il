"""Deterministic reading of a bill from the text of its PDF (package 10).

UNVERIFIED AGAINST REAL BILLS. No real bill of the Israel Electric Corporation, of a water
corporation or of a gas supplier was available. The labels below are what such bills are
commonly said to print; the fixtures (tests/intake/fixtures/, all marked SYNTHETIC) were
written by me to those labels. Until the owner supplies real samples, treat every profile
as a guess that happens to pass its own test.

How it reads. PDF text comes out line by line, but in a right-to-left document the order
of the pieces INSIDE a line is not reliable (the value may come before its label, two dates
may be swapped, table cells may be glued together). So nothing here depends on order:
a field is "the line that carries one of the field's labels" + "the value of the right
type on that line". A period is two dates on the period line, earlier first.

ADDING A SUPPLIER'S LAYOUT (docs/wp10-handoff.md has the walk-through):
  1. put the text of a real bill (personal details removed) in tests/intake/fixtures/<name>.txt;
  2. add a Profile below: the words that identify the supplier, the utility, and only the
     labels that differ from DEFAULT_LABELS;
  3. add the expected values to tests/intake/test_parsers.py (the parametrised table).
No other code changes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from app.billing.common import BillingError, to_agorot

VAT_PCT = 18
MONEY = re.compile(r"(?<![\d/.])-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?(?![\d/])|(?<![\d/.,])-?\d+(?:\.\d{1,2})?(?![\d/,]|\.\d)")
DATE = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{2})(?!\d)")
IDENT = re.compile(r"(?<![\w/.,])[A-Za-z]{0,4}[-/]?\d[\d/-]{3,24}(?![\w.,]\d)")

# field -> labels (regular expressions, tried in order). The first line that matches wins.
DEFAULT_LABELS: dict[str, tuple[str, ...]] = {
    "document_number": (r"מספר\s+חשבונית", r"חשבונית\s+מס(?:\s+קבלה)?\s+מס(?:פר|')", r"מס(?:פר|')\s+חשבון\s+תקופתי",
                        r"מס'\s+חשבונית", r"מספר\s+מסמך", r"מספר\s+ה?שובר"),
    "period": (r"תקופת\s+ה?חשבון", r"תקופת\s+ה?חיוב", r"לתקופה", r"תקופת\s+ה?צריכה"),
    "amount": (r"סה\"כ\s+לתשלום", r"סכום\s+לתשלום", r"סה\"כ\s+כולל\s+מע\"מ", r"סה\"כ\s+חשבון"),
    "amount_net": (r"סה\"כ\s+לפני\s+מע\"מ", r"סכום\s+לפני\s+מע\"מ", r"סה\"כ\s+ללא\s+מע\"מ", r"סה\"כ\s+חייב\s+במע\"מ"),
    "vat": (r"סכום\s+ה?מע\"מ", r"סה\"כ\s+מע\"מ", r"מע\"מ\s*\(?\s*1[78](?:\.0+)?\s*%\s*\)?", r"^\s*מע\"מ\b", r"\bמע\"מ\s*:?\s*$"),
    "due_date": (r"לתשלום\s+עד", r"מועד\s+אחרון\s+לתשלום", r"תאריך\s+אחרון\s+לתשלום", r"לשלם\s+עד"),
    "issue_date": (r"תאריך\s+ה?חשבונית", r"תאריך\s+ה?הפקה", r"תאריך\s+עריכת\s+ה?חשבון", r"תאריך\s+ה?מסמך", r"תאריך\s+ה?חשבון"),
    "consumption_kwh": (r"צריכה\s+בקוט\"ש", r"סה\"כ\s+צריכה\s*\(?קוט\"ש\)?", r"קוט\"ש\s+לחיוב"),
    "consumption_m3": (r"צריכה\s+במ\"ק", r"סה\"כ\s+צריכה\s*\(?מ\"ק\)?", r"כמות\s+במ\"ק", r"צריכה\s+משותפת\s*\(?מ\"ק\)?"),
    "meter_number": (r"מספר\s+ה?מונה", r"מס'\s+מונה", r"מספר\s+מד\s+ה?מים", r"מספר\s+מד"),
    "contract_number": (r"מספר\s+ה?חוזה", r"חשבון\s+חוזה", r"מספר\s+ה?צרכן", r"מספר\s+ה?נכס", r"מספר\s+לקוח", r"מספר\s+פוליסה"),
}


@dataclass(frozen=True)
class Profile:
    name: str
    utility: str
    supplier: str | None                     # the name recorded on the bill; None = read from the sender
    detect: tuple[str, ...]                  # any of these (plain text) identifies the layout
    labels: dict[str, tuple[str, ...]] = field(default_factory=dict)      # only what differs from DEFAULT_LABELS
    base_confidence: int = 90


# The order matters: the first profile whose words appear in the text is used.
PROFILES: tuple[Profile, ...] = (
    Profile("electricity_iec_v0", "electricity", "חברת החשמל לישראל", ("חברת החשמל", "חח\"י")),
    Profile("water_corporation_v0", "water", None, ("תאגיד המים", "תאגיד מים", "מי אביבים", "הגיחון", "מי רעננה", "מי שבע", "מיתב"),
            labels={"document_number": (r"מס(?:פר|')\s+חשבון\s+תקופתי", *DEFAULT_LABELS["document_number"])}),
    Profile("gas_supplier_v0", "gas", None, ("פזגז", "אמישראגז", "סופרגז", "דורגז", "גז מרכזי", "ספק הגז")),
    Profile("elevator_service_v0", "elevator", None, ("מעליות", "שירות למעלית")),
    Profile("insurance_v0", "insurance", None, ("פוליסה", "פרמיה", "חברה לביטוח")),
)
GENERIC = Profile("generic_invoice_v0", "other", None, (), base_confidence=75)


@dataclass
class ParsedBill:
    profile: str
    utility: str
    supplier_name: str | None = None
    document_number: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    amount_agorot: int | None = None
    amount_net_agorot: int | None = None
    vat_agorot: int | None = None
    due_date: date | None = None
    issue_date: date | None = None
    consumption_milli: int | None = None
    consumption_unit: str | None = None
    meter_number: str | None = None
    contract_number: str | None = None
    confidence: int = 0
    missing: list[str] = field(default_factory=list)


def normalize(text: str) -> str:
    """One spelling for the Hebrew quote marks and for invisible direction marks."""
    text = (text or "").replace("״", '"').replace("”", '"').replace("“", '"').replace("׳", "'").replace("’", "'")
    return re.sub("[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)


def lines_of(text: str) -> list[str]:
    return [" ".join(line.split()) for line in normalize(text).replace("\r", "\n").split("\n") if line.strip()]


def _strip(line: str, label: re.Match) -> str:
    return (line[:label.start()] + " " + line[label.end():]).strip()


# A line with one of these words is never the line of that field (a bare "מע"מ" label also
# appears inside "לפני מע"מ" and "כולל מע"מ").
NOT_ON_LINE: dict[str, tuple[str, ...]] = {"vat": ("לפני", "כולל", "ללא", "חייב"), "amount": ("לפני", "ללא")}


def find(lines: list[str], labels: tuple[str, ...], avoid: tuple[str, ...] = ()) -> str | None:
    """The first line carrying one of the labels, with the label itself removed."""
    for pattern in labels:
        compiled = re.compile(pattern)
        for line in lines:
            match = compiled.search(line)
            if match and not any(word in line for word in avoid):
                return _strip(line, match)
    return None


def parse_dates(text: str) -> list[date]:
    out = []
    for day, month, year in DATE.findall(text or ""):
        year_no = int(year) + (2000 if len(year) == 2 else 0)
        try:
            out.append(date(year_no, int(month), int(day)))
        except ValueError:
            continue
    return out


def money_values(text: str) -> list[int]:
    """Every amount on a line, in agorot. Dates and percentages are not amounts."""
    cleaned = DATE.sub(" ", text or "")
    cleaned = re.sub(r"\d+(?:\.\d+)?\s*%", " ", cleaned)
    out = []
    for token in MONEY.findall(cleaned):
        try:
            out.append(to_agorot(token.replace(",", "")))
        except (BillingError, ValueError, ArithmeticError):
            continue
    return out


def _one_money(rest: str | None) -> int | None:
    values = money_values(rest or "")
    return values[0] if len(values) == 1 else None            # two amounts on the line: do not guess


def _quantity_milli(rest: str | None) -> int | None:
    cleaned = DATE.sub(" ", rest or "")
    tokens = MONEY.findall(cleaned)
    if len(tokens) != 1:
        return None
    whole, _, frac = tokens[0].replace(",", "").partition(".")
    try:
        return int(whole) * 1000 + int((frac + "000")[:3]) if not whole.startswith("-") else None
    except ValueError:
        return None


def _ident(rest: str | None) -> str | None:
    match = IDENT.search(DATE.sub(" ", rest or ""))
    return match.group(0).strip("-/")[:60] if match else None


def choose_profile(text: str) -> Profile:
    text = normalize(text)
    for profile in PROFILES:
        if any(word in text for word in profile.detect):
            return profile
    return GENERIC


def looks_like_bill(text: str) -> bool:
    text = normalize(text)
    lines = lines_of(text)
    has_total = find(lines, DEFAULT_LABELS["amount"]) is not None
    has_number = find(lines, DEFAULT_LABELS["document_number"]) is not None
    # Broad on purpose: a document that only MIGHT be a bill waits for a person, it is not filed as "other".
    return has_total or has_number or "חשבונית מס" in text or "חשבון תקופתי" in text


def parse(text: str) -> ParsedBill:
    """Read what can be read with certainty. A field that is absent, or ambiguous on its
    line, stays None and is listed in `missing`; nothing is guessed."""
    profile = choose_profile(text)
    labels = {**DEFAULT_LABELS, **profile.labels}
    lines = lines_of(text)
    bill = ParsedBill(profile=profile.name, utility=profile.utility, supplier_name=profile.supplier)
    bill.document_number = _ident(find(lines, labels["document_number"]))
    period = sorted(parse_dates(find(lines, labels["period"]) or ""))
    if len(period) == 2:
        bill.period_start, bill.period_end = period
    bill.amount_agorot = _one_money(find(lines, labels["amount"], NOT_ON_LINE["amount"]))
    bill.amount_net_agorot = _one_money(find(lines, labels["amount_net"]))
    bill.vat_agorot = _one_money(find(lines, labels["vat"], NOT_ON_LINE["vat"]))
    for name in ("due_date", "issue_date"):
        dates = parse_dates(find(lines, labels[name]) or "")
        setattr(bill, name, dates[0] if len(dates) == 1 else None)
    for unit, key in (("kwh", "consumption_kwh"), ("m3", "consumption_m3")):
        quantity = _quantity_milli(find(lines, labels[key]))
        if quantity is not None:
            bill.consumption_milli, bill.consumption_unit = quantity, unit
            break
    bill.meter_number = _ident(find(lines, labels["meter_number"]))
    bill.contract_number = _ident(find(lines, labels["contract_number"]))

    bill.missing = [name for name in ("document_number", "amount_agorot") if getattr(bill, name) is None]
    if bill.period_start is None and bill.issue_date is None:
        bill.missing.append("period")
    confidence = profile.base_confidence
    confidence -= 30 * len(bill.missing)
    if bill.amount_net_agorot is None or bill.vat_agorot is None:
        confidence -= 10                       # the total could not be cross-checked
    elif not totals_consistent(bill.amount_agorot, bill.amount_net_agorot, bill.vat_agorot):
        confidence -= 40
    bill.confidence = max(0, min(100, confidence))
    return bill


def totals_consistent(total: int | None, net: int | None, vat: int | None, tolerance: int = 5) -> bool:
    """net + VAT = total (to 5 agorot), and the VAT is 18% of the net or zero (exempt lines
    make it smaller, never larger)."""
    if total is None or net is None or vat is None:
        return True
    if abs(net + vat - total) > tolerance:
        return False
    return vat <= (net * VAT_PCT + 50) // 100 + tolerance


# ---- notices ---------------------------------------------------------------------------
NOTICE_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("abnormal_consumption", ("צריכה חריגה", "צריכה גבוהה מהרגיל", "חשד לנזילה", "חריגה בצריכת", "צריכת מים חריגה")),
    ("planned_outage", ("הפסקת מים מתוכננת", "הפסקת חשמל מתוכננת", "הפסקת מים יזומה", "הפסקת חשמל יזומה",
                        "הפסקה מתוכננת", "הפסקה יזומה", "ניתוק מתוכנן")),
)
UTILITY_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("water", ("מים", "מונה המים", "תאגיד המים")), ("electricity", ("חשמל",)), ("gas", ("גז",)),
    ("elevator", ("מעלית",)), ("insurance", ("ביטוח", "פוליסה")),
)


def notice_type(text: str) -> str | None:
    text = normalize(text)
    for kind, words in NOTICE_WORDS:
        if any(word in text for word in words):
            return kind
    return None


def utility_of(text: str) -> str:
    for utility, words in UTILITY_WORDS:
        if any(word in text for word in words):
            return utility
    return "other"


# Phrases that ask to change how a supplier is paid. Such a request is NEVER acted on from an
# e-mail; it only makes the message wait for a person, with a warning.
PAYMENT_CHANGE_WORDS = ("פרטי חשבון הבנק שלנו השתנו", "חשבון בנק חדש", "שינוי פרטי בנק", "שינוי פרטי חשבון", "עדכון פרטי בנק",
                        "עדכון פרטי חשבון", "פרטי התשלום שלנו השתנו", "יש להעביר לחשבון הבא", "new bank account",
                        "bank details have changed", "updated bank details")


def asks_payment_change(text: str) -> bool:
    lowered = (text or "").lower()
    return any(word in lowered for word in PAYMENT_CHANGE_WORDS)
