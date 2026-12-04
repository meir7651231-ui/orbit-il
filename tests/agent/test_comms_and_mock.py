"""'הסר' (comms_level=essential_only) in the outgoing message path, and the word-boundary
matching of MockLLM."""
from __future__ import annotations

from sqlalchemy import select

from app.adapters.mock_llm import FALLBACK_TEXT, MockLLM, Rule, contains_phrase, tokenize
from app.agent import tools
from app.billing import notify
from app.core import messaging, timeutil
from app.core import models as m
from tests.agent.conftest import MONDAY_NOON, PHONES


def _set_level(db, world, who, level):
    world.people[who].comms_level = level
    db.commit()


def test_essential_only_blocks_non_essential_proactive_messages(db, world):
    _set_level(db, world, "owner2", m.CommsLevel.ESSENTIAL_ONLY)
    phone = PHONES["owner2"]
    provider_before = len(__import__("app.adapters.factory", fromlist=["x"]).get_messaging().sent)
    blocked = [
        messaging.send_template(db, phone, "building_maintenance_notice", {"text": "הפסקת מים מחר"}),
        messaging.send_template(db, phone, "ticket_update", {"text": "עדכון על הקריאה"}),
        messaging.send_template(db, phone, "satisfaction_check", {"text": "האם טופל?"}),
        messaging.send_text(db, phone, "הודעה כללית לדיירים"),
        messaging.send_document(db, phone, "reports/monthly.pdf", "הדוח החודשי"),
    ]
    for row in blocked:
        assert row.status == m.OutboxStatus.SUPPRESSED and row.sent_at is None and row.essential is False
        assert row.last_error == messaging.SUPPRESSED_NOTE and row.attempts == 0
    from app.adapters import factory

    assert len(factory.get_messaging().sent) == provider_before, "nothing reached the provider"
    # the dispatcher never picks a suppressed row up later
    assert messaging.dispatch_due(db) == 0


def test_essential_only_still_gets_billing_emergency_and_replies(db, world):
    _set_level(db, world, "owner2", m.CommsLevel.ESSENTIAL_ONLY)
    phone, person = PHONES["owner2"], world.people["owner2"]
    sent = [
        messaging.send_template(db, phone, "payment_request", {"text": "בקשת תשלום"}),
        messaging.send_template(db, phone, "debt_reminder_1", {"text": "תזכורת"}),
        notify.send(db, person, "debt_notice", "הודעת פיגור", building_id=world.building.id),
        notify.send_file(db, person, "receipts/r.pdf", "קבלה", building_id=world.building.id),
        messaging.send_text(db, phone, "ריח גז בבניין, נא לצאת", emergency=True),
        messaging.send_text(db, phone, "תשובה לשאלה שלך", proactive=False),
        messaging.send_text(db, phone, "קוד הכניסה שלך: 123456", essential=True),
    ]
    assert all(row.status == m.OutboxStatus.SENT and row.essential for row in sent)


def test_committee_and_everyone_else_are_unaffected(db, world):
    _set_level(db, world, "chair", m.CommsLevel.ESSENTIAL_ONLY)
    assert messaging.send_template(db, PHONES["chair"], "committee_approval_request", {"text": "x"}).status == m.OutboxStatus.SENT
    assert messaging.send_template(db, PHONES["chair"], "building_maintenance_notice", {"text": "x"}).status == m.OutboxStatus.SUPPRESSED
    # a person who did not write "הסר", and a phone that is not a person at all
    assert messaging.send_template(db, PHONES["debtor"], "building_maintenance_notice", {"text": "x"}).status == m.OutboxStatus.SENT
    assert messaging.send_text(db, "+972521234567", "x").status == m.OutboxStatus.SENT


def test_remove_while_a_message_is_waiting_for_the_morning(db, world):
    night = MONDAY_NOON.replace(hour=23)
    timeutil.set_clock(lambda: night)
    waiting = messaging.send_template(db, PHONES["owner2"], "building_maintenance_notice", {"text": "הפסקת מים"})
    billing = messaging.send_template(db, PHONES["owner2"], "payment_request", {"text": "בקשת תשלום"})
    assert waiting.status == billing.status == m.OutboxStatus.QUEUED
    _set_level(db, world, "owner2", m.CommsLevel.ESSENTIAL_ONLY)
    morning = MONDAY_NOON.replace(day=8, hour=9)
    assert messaging.dispatch_due(db, now=morning) == 1
    db.refresh(waiting)
    db.refresh(billing)
    assert waiting.status == m.OutboxStatus.SUPPRESSED and billing.status == m.OutboxStatus.SENT


def test_remove_through_the_conversation_then_proactive_is_blocked(db, chat, world):
    assert "הודעות חובה בלבד" in chat.say(PHONES["owner2"], "הסר")[0]
    assert messaging.send_template(db, PHONES["owner2"], "ticket_update", {"text": "x"}).status == m.OutboxStatus.SUPPRESSED
    assert "350.00" in chat.say(PHONES["owner2"], "מה היתרה שלי?")[0], "the agent still answers the person"
    chat.say(PHONES["owner2"], "הצטרף")
    assert messaging.send_template(db, PHONES["owner2"], "ticket_update", {"text": "x"}).status == m.OutboxStatus.SENT
    actions = db.scalars(select(m.AuditLog.action).where(m.AuditLog.action == "comms_level_changed")).all()
    assert len(actions) == 2


# ---- MockLLM word boundaries -------------------------------------------------------------------------
TOOLS = [{"name": name} for name in ("get_my_balance", "get_payment_link", "open_ticket", "request_human",
                                      "report_emergency", "get_building_info", "set_comms_level")]


def _turn(text: str, tools_=None):
    return MockLLM().run_turn("s", [{"role": "user", "content": text}], TOOLS if tools_ is None else tools_)


def test_mock_keywords_match_whole_words_only():
    assert [c.name for c in _turn("הגזבר לא עונה לי").tool_calls] != ["report_emergency"]
    assert _turn("הגזמתם עם המחיר").tool_calls == [] or _turn("הגזמתם עם המחיר").tool_calls[0].name != "report_emergency"
    assert _turn("אני גר ברחוב הרצל").text == FALLBACK_TEXT                   # "חוב" inside "רחוב"
    assert _turn("ראש העיר ביקר כאן").text == FALLBACK_TEXT                    # "אש" inside "ראש"
    assert _turn("הנציגות החליטה משהו").tool_calls[0].name == "get_building_info"   # not "נציג"
    assert _turn("צריך להחסיר מהרשימה").text == FALLBACK_TEXT                  # "הסר" inside "להחסיר"
    assert _turn("היינו בחופשה").text == FALLBACK_TEXT                         # "הי" inside "היינו"


def test_mock_keywords_still_match_with_hebrew_prefixes_and_punctuation():
    assert _turn("יש ריח של גז בחדר המדרגות").tool_calls[0].name == "report_emergency"
    assert _turn("מה היתרה שלי?").tool_calls[0].name == "get_my_balance"
    assert _turn("ומה לגבי החוב?").tool_calls[0].name == "get_my_balance"
    assert _turn("תעבירו אותי לנציג!").tool_calls[0].name == "request_human"
    assert _turn("שריפה!!!").tool_calls[0].name == "report_emergency"
    assert _turn("הסר").tool_calls[0].arguments == {"level": "essential_only"}
    assert contains_phrase(tokenize("שהגז דולף"), "גז") and not contains_phrase(tokenize("גזבר"), "גז")


def test_mock_substring_mode_and_unless_and_followup():
    llm = MockLLM([Rule(("גז",), text="substring", whole_word=False), Rule(("x",), text="never")])
    assert llm.run_turn("s", [{"role": "user", "content": "הגזבר"}], []).text == "substring"
    assert _turn("אין שריפה, סתם שאלה").text == FALLBACK_TEXT
    history = [{"role": "user", "content": "יש נזילה מהתקרה"},
               {"role": "assistant", "content": "כדי לפתוח קריאה אני צריך לדעת איפה בדיוק בבניין התקלה נמצאת"},
               {"role": "user", "content": "בחניון"}]
    call = MockLLM().run_turn("s", history, tools.TOOL_DEFINITIONS).tool_calls[0]
    assert call.name == "open_ticket"
    assert call.arguments == {"category": "plumbing", "urgency": "normal", "location": "בחניון",
                              "description": "יש נזילה מהתקרה", "inside_private_unit": False}


def test_mock_fills_every_required_argument_of_the_real_tool_schemas():
    samples = {"get_my_balance": "מה היתרה שלי?", "get_payment_link": "קישור", "get_my_receipts": "שלח קבלה מספר 3",
               "open_ticket": "דחוף, נזילה בלובי", "get_ticket_status": "מה הסטטוס של קריאה 12", "add_to_ticket": "תוסיף לקריאה שזה החמיר",
               "get_building_info": "מי האינסטלטור", "get_schedule": "מתי מגיע הגנן", "request_human": "השכן מרעיש",
               "set_comms_level": "הצטרף", "report_emergency": "יש ריח של גז"}
    by_name = {t["name"]: t for t in tools.TOOL_DEFINITIONS}
    for name, text in samples.items():
        call = _turn(text, tools.TOOL_DEFINITIONS).tool_calls[0]
        assert call.name == name, (text, call.name)
        schema = by_name[name]["input_schema"]
        assert set(call.arguments) == set(schema["required"])
        for key, value in call.arguments.items():
            spec = schema["properties"][key]
            if "enum" in spec:
                assert value in spec["enum"], (name, key, value)
    assert _turn("שלח קבלה מספר 3", tools.TOOL_DEFINITIONS).tool_calls[0].arguments["receipt_number"] == 3
    assert _turn("מה הסטטוס של קריאה 12", tools.TOOL_DEFINITIONS).tool_calls[0].arguments["ticket_id"] == 12
