"""Criterion 4: quote extraction from 15 sample vendor messages. MockLLM (through
LLMProvider.run_turn and the tool `record_vendor_reply`) extracts the 10 understandable
ones correctly; the other 5 produce a clarifying question to the vendor and no quote.

Also: what the code does when the model misbehaves or is down, and the prompt itself.
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.adapters import factory
from app.adapters.base import LLMTurn, ToolCall
from app.core import models as m
from app.dispatch import jobs, quote_parse, quotes, tickets, vendor_agent
from tests.agent.conftest import PHONES

S = m.TicketStatus
TODAY = date(2026, 12, 7)            # Monday (the clock of the fixtures)

# (message, amount as said in agorot, includes VAT, gross in agorot, date or None)
CLEAR = [
    ("אלף מאתיים כולל", 120_000, True, 120_000, None),
    ("850+מעמ יום ג'", 85_000, False, 100_300, date(2026, 12, 8)),
    ("3,500 ש\"ח לא כולל מע\"מ, 14.12", 350_000, False, 413_000, date(2026, 12, 14)),
    ("שלושת אלפים וחמש מאות כולל מע\"מ", 350_000, True, 350_000, None),
    ("היי, 1200 שקל כולל מע״מ, יכול להגיע מחר ב-10", 120_000, True, 120_000, date(2026, 12, 8)),
    ("אלף וחצי פלוס מעמ, ביום חמישי", 150_000, False, 177_000, date(2026, 12, 10)),
    ("₪2,400 כולל מע\"מ. אגיע ביום ראשון בין 9 ל-11, שנה אחריות", 240_000, True, 240_000, date(2026, 12, 13)),
    ("המחיר 650 לפני מע\"מ, עוד 3 ימים", 65_000, False, 76_700, date(2026, 12, 10)),
    ("אלפיים שלוש מאות חמישים כולל הכול, מחרתיים", 235_000, True, 235_000, date(2026, 12, 9)),
    ("קריאה 1: 5 אלף + מע\"מ, 12 חודשים אחריות על העבודה", 500_000, False, 590_000, None),
]
# (message, why it is not a usable quote)
UNCLEAR = [
    ("בין 800 ל-1200 תלוי מה אמצא", "a range"),
    ("900", "no word about VAT"),
    ("בערך אלפיים כולל", "an approximation"),
    ("צריך לבוא לראות לפני שאני נותן מחיר", "no price"),
    ("1000 עבודה ועוד 500 חלקים", "two amounts, no total"),
]


def test_there_are_fifteen_samples_ten_clear():
    assert len(CLEAR) == 10 and len(UNCLEAR) == 5


def _open_quote(flow, db, world) -> tuple[m.Ticket, m.Quote]:
    ticket = jobs.open_ticket(db, world.building.id, category="plumbing", description="החלפת צינור בחדר המדרגות",
                              location="חדר מדרגות", reporter_person_id=world.people["owner2"].id, estimate_agorot=120_000)
    db.commit()
    return ticket, quotes.of_ticket(db, ticket.id)[0]


@pytest.mark.parametrize("text,amount,includes_vat,gross,eta", CLEAR)
def test_clear_quote_is_extracted_by_the_mock_llm(flow, db, world, text, amount, includes_vat, gross, eta):
    ticket, quote = _open_quote(flow, db, world)
    llm = factory.get_llm()
    reply = flow.say("plumber", text)[-1]
    call = llm.calls[-1]
    assert [t["name"] for t in call["tools"]] == ["record_vendor_reply"], "extraction goes through the LLM provider"
    db.refresh(quote)
    assert (quote.status, quote.amount_agorot, quote.includes_vat, quote.eta_date) == (
        m.QuoteStatus.RECEIVED, amount, includes_vat, eta)
    assert quotes.gross_agorot(quote) == gross
    assert f"{gross // 100:,}.{gross % 100:02d} ₪" in reply, "the recorded price is echoed back to the vendor"
    if gross <= world.building.quotes_limit_agorot:
        assert flow.ticket(ticket.id).status == S.AWAITING_APPROVAL, "the single quote that was asked for is in"
    else:                                   # the price turned out above the 3,000 NIS limit: two more vendors are asked
        assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES and len(quotes.of_ticket(db, ticket.id)) == 3


@pytest.mark.parametrize("text,why", UNCLEAR)
def test_unclear_quote_gets_a_clarifying_question(flow, db, world, text, why):
    ticket, quote = _open_quote(flow, db, world)
    reply = flow.say("plumber", text)[-1]
    db.refresh(quote)
    assert quote.status == m.QuoteStatus.REQUESTED and quote.amount_agorot is None, why
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES
    assert "מע\"מ" in reply and "?" in reply or "מחיר סופי אחד" in reply, reply
    assert f"קריאה מספר {ticket.id}" in reply
    assert tickets.last_event(db, ticket.id, "vendor_unclear") is not None
    assert flow.sent_to("chair") == [], "nothing reaches the committee from an unclear message"
    # the vendor answers the question: now it is recorded
    flow.say("plumber", "1,100 כולל מע\"מ")
    db.refresh(quote)
    assert (quote.status, quote.amount_agorot, quote.includes_vat) == (m.QuoteStatus.RECEIVED, 110_000, True)


def test_price_without_vat_is_asked_about_vat_specifically(flow, db, world):
    _open_quote(flow, db, world)
    reply = flow.say("plumber", "900")[-1]
    assert "האם המחיר של 900.00 ₪ כולל מע\"מ?" in reply


def test_three_unclear_answers_go_to_a_human(flow, db, world):
    ticket, quote = _open_quote(flow, db, world)
    for _ in range(2):
        assert "מחיר סופי אחד" in flow.say("plumber", "תלוי, צריך לראות")[-1]
    sent = flow.say_all("plumber", "אמרתי שתלוי")
    assert any(to == PHONES["admin"] for to, _ in sent), "the owner is told"
    assert any("נציג אנושי" in text for to, text in sent if to != PHONES["admin"])
    assert flow.chat.conversation(flow.phone("plumber")).handoff_status == m.HandoffStatus.PENDING


def test_vendor_can_correct_a_recorded_quote_before_the_decision(flow, db, world):
    ticket, quote = _open_quote(flow, db, world)
    flow.say("plumber", "1,300 כולל מע\"מ")
    first = len(flow.sent_to("chair"))
    flow.say("plumber", "טעות, 1,250 כולל מע\"מ")
    db.refresh(quote)
    assert quote.amount_agorot == 125_000
    assert len(flow.sent_to("chair")) > first and "הצעת המחיר עודכנה" in flow.sent_to("chair")[-2]
    flow.say("chair", f"אשר קריאה {ticket.id}")
    assert flow.ticket(ticket.id).approved_agorot == 125_000
    # after the decision the quote is closed to changes
    with pytest.raises(ValueError):
        quotes.record(db, quote, amount_agorot=99_000, includes_vat=True)


# ---- the model is never trusted --------------------------------------------------------------------------
class ScriptedLLM:
    """A "model" that answers whatever the test tells it to."""

    def __init__(self, arguments: dict | None, confident: bool = True) -> None:
        self.arguments, self.confident, self.calls = arguments, confident, []

    def run_turn(self, system, history, tools):
        self.calls.append({"system": system, "history": history, "tools": tools})
        if self.arguments is None:
            return LLMTurn(text="המחיר הוא 100 שקל", tool_calls=[], confident=True)
        return LLMTurn(text=None, tool_calls=[ToolCall(id="t1", name="record_vendor_reply", arguments=self.arguments)],
                       confident=self.confident)


BASE = {"intent": "quote", "amount_ils": 1200, "vat": "included", "date": None, "time": None, "warranty": None, "clear": True}


@pytest.mark.parametrize("arguments,confident,why", [
    ({**BASE, "amount_ils": 120}, True, "an amount the vendor did not write"),
    ({**BASE, "amount_ils": 99_999_999}, True, "out of range"),
    ({**BASE, "amount_ils": "1200"}, True, "not a number"),
    ({**BASE, "vat": "maybe"}, True, "VAT not stated"),
    ({**BASE, "clear": False}, True, "the model itself is unsure"),
    (BASE, False, "low confidence"),
    (None, True, "no tool call at all"),
    ({**BASE, "date": "2031-01-01"}, True, "a date years away"),
])
def test_a_misbehaving_model_cannot_record_a_quote(flow, db, world, arguments, confident, why):
    ticket, quote = _open_quote(flow, db, world)
    factory.override("llm", ScriptedLLM(arguments, confident))
    flow.say("plumber", "1200 כולל מעמ")
    db.refresh(quote)
    assert quote.status == m.QuoteStatus.REQUESTED and quote.amount_agorot is None, why
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES


def test_a_well_behaved_model_is_accepted_and_gets_a_static_prompt(flow, db, world):
    ticket, quote = _open_quote(flow, db, world)
    scripted = ScriptedLLM({**BASE, "date": "2026-12-09", "warranty": "שנה אחריות"})
    factory.override("llm", scripted)
    flow.say("plumber", "1200 כולל מעמ ביום רביעי, שנה אחריות")
    db.refresh(quote)
    assert (quote.amount_agorot, quote.includes_vat, quote.eta_date, quote.warranty_text) == (
        120_000, True, date(2026, 12, 9), "שנה אחריות")
    call = scripted.calls[0]
    system = call["system"]
    assert system == vendor_agent.compose_system_prompt() and "record_vendor_reply" in system and "{{" not in system
    for private in ("הדקל", "יוסי", "אינסטלציה מהירה", "050", PHONES["plumber"]):
        assert private not in system, "the system prompt carries no building, resident or vendor data"
    user = call["history"][0]["content"]
    assert "today: 2026-12-07" in user and "expect: quote" in user and "1200 כולל מעמ ביום רביעי" in user
    assert "יוסי" not in user and "050" not in user, "the model sees the vendor's message only"
    tool = call["tools"][0]
    assert tool["strict"] is True and tool["input_schema"]["additionalProperties"] is False
    assert set(tool["input_schema"]["required"]) == set(tool["input_schema"]["properties"])


def test_llm_down_falls_back_to_the_parser_and_tells_the_owner(flow, db, world):
    ticket, quote = _open_quote(flow, db, world)
    factory.get_llm().fail = True
    sent = flow.say_all("plumber", "850+מעמ יום ג'")
    db.refresh(quote)
    assert (quote.status, quote.amount_agorot, quote.includes_vat, quote.eta_date) == (
        m.QuoteStatus.RECEIVED, 85_000, False, date(2026, 12, 8))
    assert any(to == PHONES["admin"] and "מודל השפה" in text for to, text in sent)
    assert db.scalar(select(m.AuditLog.id).where(m.AuditLog.action == "llm_failure")) is not None


# ---- the parser itself (pure functions) ----------------------------------------------------------------------
@pytest.mark.parametrize("text,amount,includes_vat,gross,eta", CLEAR)
def test_parser_reads_the_clear_samples(text, amount, includes_vat, gross, eta):
    parsed = quote_parse.parse_reply(text, TODAY)
    assert parsed.clear and (parsed.amount_agorot, parsed.vat == "included", parsed.eta_date) == (amount, includes_vat, eta)


@pytest.mark.parametrize("text,why", UNCLEAR)
def test_parser_refuses_the_unclear_samples(text, why):
    assert not quote_parse.parse_reply(text, TODAY).clear, why


@pytest.mark.parametrize("text,expected", [
    ("מחר ב-10", (date(2026, 12, 8), "10:00")), ("יום שלישי בבוקר", (date(2026, 12, 8), None)),
    ("ביום שני", (date(2026, 12, 14), None)), ("היום בשעה 16:30", (date(2026, 12, 7), "16:30")),
    ("15.12 בין 9 ל-11", (date(2026, 12, 15), "09:00")), ("3/1", (date(2027, 1, 3), None)),
    ("אעדכן בהמשך", (None, None)),
])
def test_parser_dates_and_hours(text, expected):
    hour = quote_parse.parse_time(text)
    assert (quote_parse.parse_date(text, TODAY), hour.strftime("%H:%M") if hour else None) == expected


@pytest.mark.parametrize("text,minutes", [("20 דקות", 20), ("רבע שעה", 15), ("בדרך, חצי שעה", 30), ("עשר דקות", 10),
                                          ("תוך שעה", 60), ("5 דק'", 5), ("מיד יוצא", None)])
def test_parser_minutes(text, minutes):
    assert quote_parse.parse_minutes(text) == minutes


def test_parser_ignores_numbers_that_are_not_prices():
    for text in ("קריאה 3120 כולל", "050-1234567", "אחריות 12 חודשים", "יום 14.12 בשעה 10:00", "קומה 3 דירה 12"):
        assert quote_parse.parse_amount(text)[0] is None, text
    assert quote_parse.parse_invoice_number("חשבונית מס' 4471 על סך 300") == "4471"
