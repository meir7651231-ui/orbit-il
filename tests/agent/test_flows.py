"""Tickets and the extension points for package 5, the handoff queue API, committee
commands, the WhatsApp templates file, and the terminal chat script (criterion 1)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select

from app.agent import committee_commands, events, handoff
from app.billing import debt
from app.core import documents, messaging, timeutil
from app.core import models as m
from tests.agent.conftest import MONDAY_NOON, PHONES

REPO = Path(__file__).resolve().parents[2]


# ---- tickets and events -----------------------------------------------------------------------------
def test_ticket_is_recorded_and_announced_to_package_5(db, chat, world):
    opened, updated = [], []
    events.on_ticket_opened(lambda db_, ticket, info: opened.append((ticket.id, info)))
    events.on_ticket_updated(lambda db_, ticket, event: updated.append((ticket.id, event.type)))
    reply = chat.say(PHONES["owner2"], "המנורה בלובי לא עובדת", "lamp.jpg")[0]
    ticket = db.scalars(select(m.Ticket)).one()
    assert f"פתחתי קריאה מספר {ticket.id}" in reply and "התמונה ששלחת צורפה" in reply
    # Edited by package 5 (docs/changes.md): package 5's own handler now runs as well. This building has no
    # electrician, so its triage hands the ticket to the owner (escalated). The agent itself still created the
    # ticket as `new` with exactly these two events, and assigned nothing.
    assert (ticket.building_id, ticket.reporter_person_id, ticket.category, ticket.status, ticket.urgency) == (
        world.building.id, world.people["owner2"].id, "electric", m.TicketStatus.ESCALATED, m.TicketUrgency.NORMAL)
    assert ticket.assigned_vendor_id is None and ticket.estimated_agorot is None, "no dispatch in package 4"
    rows = db.scalars(select(m.TicketEvent).where(m.TicketEvent.ticket_id == ticket.id).order_by(m.TicketEvent.id)).all()
    types = [row.type for row in rows]
    assert types[:2] == ["opened", "photo_added"]
    assert next(row for row in rows if row.type == "triaged").data_json["from"] == "new"
    assert len(opened) == 1 and opened[0][0] == ticket.id
    info = opened[0][1]
    assert info["media_paths"] == ["lamp.jpg"] and info["reporter_person_id"] == world.people["owner2"].id
    assert info["source"] == "tool" and info["verified_reporter"] is True and info["conversation_id"]
    chat.say(PHONES["owner2"], "תוסיף לקריאה שעכשיו גם המנורה בקומה 1 כבתה")
    chat.say(PHONES["owner2"], "", "second.jpg")
    assert updated == [(ticket.id, "note_added"), (ticket.id, "photo_added")]
    assert db.scalar(select(func.count()).select_from(m.EmergencyDispatch)) == 0
    assert db.scalar(select(func.count()).select_from(m.Quote)) == 0


def test_emergency_goes_to_the_registered_handler_instead_of_the_fallback_alert(db, chat, world):
    got = []
    # Edited by package 5 (docs/changes.md): package 5 now registers a dispatch handler of its own, which messages
    # the on-call vendor, the committee and the owner. It is removed here so the test keeps checking the agent
    # alone (the dispatch is covered in tests/dispatch/test_emergency.py); conftest restores the handlers afterwards.
    events.emergency_reported_handlers.clear()
    events.on_emergency_reported(lambda db_, ticket, info: got.append((ticket.urgency.value, info["kind"], info["trade"],
                                                                         info["life_threatening"], info["source"])))
    sent = chat.say_all(PHONES["owner2"], "אני תקוע במעלית")
    assert got == [("emergency", "elevator_trapped", "elevator", True, "keyword")]
    assert [to for to, _ in sent] == [PHONES["owner2"]], "with a handler registered the agent sends no alert of its own"


def test_a_failing_handler_does_not_lose_the_ticket_or_the_reply(db, chat, world):
    def broken(db_, ticket, info):
        db_.add(m.TicketEvent(ticket_id=ticket.id, actor="system", type="half_done", data_json={}))
        db_.flush()
        raise RuntimeError("package 5 bug")

    events.on_ticket_opened(broken)
    sent = chat.say_all(PHONES["owner2"], "המנורה בלובי לא עובדת")
    ticket = db.scalars(select(m.Ticket)).one()
    assert any(to == PHONES["owner2"] and "פתחתי קריאה" in body for to, body in sent)
    assert any(to == PHONES["admin"] for to, _ in sent), "the owner is told"
    types = db.scalars(select(m.TicketEvent.type).where(m.TicketEvent.ticket_id == ticket.id)
                       .order_by(m.TicketEvent.id)).all()
    # Edited by package 5 (docs/changes.md): the events of package 5's own (working) handler follow "opened".
    assert types[0] == "opened" and "half_done" not in types, "the handler's partial work was rolled back"
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "agent_handler_error")) == 1


def test_ticket_status_uses_package_5_provider_and_only_own_tickets(db, chat, world):
    chat.say(PHONES["owner2"], "המנורה בלובי לא עובדת")
    mine = db.scalars(select(m.Ticket)).one()
    theirs = m.Ticket(building_id=world.building.id, reporter_person_id=world.people["debtor"].id, category="plumbing",
                      location="גג", description="נזילה בגג", status=m.TicketStatus.SCHEDULED)
    db.add(theirs)
    db.commit()
    events.set_ticket_status_provider(lambda db_, ticket_id: {
        "status_he": "בעל המקצוע בדרך", "vendor_name": "אור חשמל",
        "expected_arrival": MONDAY_NOON + timedelta(hours=3), "last_update_he": "אושר על ידי הספק."})
    reply = chat.say(PHONES["owner2"], "מה הסטטוס?")[0]
    assert f"קריאה מספר {mine.id}" in reply and "בעל המקצוע בדרך" in reply and "אור חשמל" in reply
    assert "הגעה משוערת: יום שני, 7.12.2026, בשעה 15:00" in reply and "אושר על ידי הספק." in reply
    assert "גג" not in reply and f"קריאה מספר {theirs.id}" not in reply
    assert "לא מצאתי קריאה כזאת" in chat.say(PHONES["owner2"], f"מה הסטטוס של קריאה {theirs.id}")[0]
    # a second reporter that package 5 merged into the ticket sees it too
    db.add(m.TicketEvent(ticket_id=theirs.id, actor=f"person:{world.people['owner2'].id}", type="report_added", data_json={}))
    db.commit()
    assert f"קריאה מספר {theirs.id}" in chat.say(PHONES["owner2"], f"מה הסטטוס של קריאה {theirs.id}")[0]


def test_schedule_provider(db, chat, world):
    events.set_schedule_provider(lambda db_, building_id, trade: [
        {"title": "ניקיון חדר מדרגות", "next_due_text": "מחר, יום שלישי, בבוקר", "vendor_name": "מבריק"}])
    reply = chat.say(PHONES["owner2"], "מתי מגיע המנקה?")[0]
    assert "ניקיון חדר מדרגות (מבריק): המועד הבא מחר, יום שלישי, בבוקר" in reply


def test_vendor_message_goes_to_package_5_handler(db, chat, world):
    assert "בעלי מקצוע" in chat.say(PHONES["plumber"], "אני בדרך")[0]
    got = []
    events.on_vendor_message(lambda db_, vendor, conversation, message, inbound: got.append((vendor.name, inbound.text)) or True)
    assert chat.say(PHONES["plumber"], "אלף מאתיים כולל") == []
    assert got == [("אינסטלציה מהירה", "אלף מאתיים כולל")]


def test_every_message_and_decision_is_logged(db, chat, world):
    chat.say(PHONES["debtor"], "כמה אני חייב?")
    conversation = chat.conversation(PHONES["debtor"])
    rows = db.scalars(select(m.Message).where(m.Message.conversation_id == conversation.id).order_by(m.Message.id)).all()
    assert [r.direction.value for r in rows] == ["in", "out"]
    assert rows[1].llm_tool_calls_json[0]["name"] == "get_my_balance" and rows[1].provider_message_id
    log = db.scalars(select(m.AuditLog).where(m.AuditLog.entity == "conversations", m.AuditLog.entity_id == conversation.id)).all()
    assert [r.action for r in log] == ["agent_reply"] and log[0].after_json["tools"] == ["get_my_balance"]


# ---- handoff queue API (for package 6) -------------------------------------------------------------------
def test_handoff_queue_take_reply_resolve(db, chat, world):
    chat.say(PHONES["owner2"], "נציג")
    queue = handoff.pending(db)
    assert len(queue) == 1 and queue[0]["reason"] == "resident_request" and queue[0]["person_name"] == "יוסי כהן"
    assert handoff.pending(db, building_id=world.other.id) == []
    conversation_id = queue[0]["conversation_id"]
    handoff.take(db, conversation_id, world.people["admin"].id)
    db.commit()
    assert chat.say(PHONES["owner2"], "הלו?") == [], "the agent is silent while a human holds the conversation"
    message = handoff.reply_as_human(db, conversation_id, world.people["admin"].id, "שלום, כאן רועי מהחברה. איך אפשר לעזור?")
    db.commit()
    assert message.direction == m.MessageDirection.OUT and "אוטומטי" not in message.body
    handoff.resolve(db, conversation_id, world.people["admin"].id, "טופל בטלפון")
    db.commit()
    assert chat.conversation(PHONES["owner2"]).handoff_status == m.HandoffStatus.NONE
    assert "350.00" in chat.say(PHONES["owner2"], "מה היתרה שלי?")[0]
    actions = db.scalars(select(m.AuditLog.action).where(m.AuditLog.action.like("handoff_%")).order_by(m.AuditLog.id)).all()
    assert actions == ["handoff_requested", "handoff_alert", "handoff_taken", "handoff_reply", "handoff_resolved"]


def test_second_request_joins_the_open_handoff_without_a_second_alert(db, chat, world):
    first = chat.say_all(PHONES["owner2"], "נציג")
    second = chat.say_all(PHONES["owner2"], "אפשר לקבל הנחה?")
    assert sum(to == PHONES["admin"] for to, _ in first) == 1 and sum(to == PHONES["admin"] for to, _ in second) == 0
    assert len(handoff.pending(db)[0]["items"]) == 2


# ---- committee commands -------------------------------------------------------------------------------------
def test_command_parsing():
    parse = committee_commands.parse
    assert (parse("אשר דייר 12").kind, parse("אשר דייר 12").approve, parse("אשר דייר 12").ref_id) == ("resident", True, 12)
    assert (parse("דחה מכתב 5 כי כבר שילם").kind, parse("דחה מכתב 5 כי כבר שילם").approve) == ("letter", False)
    assert parse("דחה מכתב 5 כי כבר שילם").note == "כי כבר שילם"
    assert (parse("approve:letter:7").kind, parse("reject:resident:3").approve) == ("letter", False)
    assert parse("אשר את המכתב 5").kind == "letter"
    # Edited by package 5 (docs/changes.md): "קריאה" is now a registered kind; an unknown word still parses to no kind.
    assert parse("אשר קריאה 9").kind == "ticket" and parse("אשר קריאה 9").raw_kind == "קריאה"
    assert parse("אשר בקשה 9").kind is None and parse("אשר בקשה 9").raw_kind == "בקשה"
    for text in ("מה היתרה שלי?", "אשר", "אני מאשר שקיבלתי", "דחה", ""):
        assert parse(text) is None


def test_package_5_can_register_a_kind(db, chat, world):
    calls = []

    @committee_commands.register("quote_test", aliases=("הצעה לבדיקה",))
    def decide(db_, sender, ref_id, approve, note):
        calls.append((sender.person_id, ref_id, approve, note))
        return "ההצעה אושרה."

    try:
        assert "ההצעה אושרה." in chat.say(PHONES["chair"], "אשר הצעה לבדיקה 44 בתנאי שיגיעו השבוע")[0]
        assert calls == [(world.people["chair"].id, 44, True, "בתנאי שיגיעו השבוע")]
        assert chat.say(PHONES["owner2"], "אשר הצעה לבדיקה 44") and len(calls) == 1, "not a committee member: not a command"
        assert "מורשה לאשר" in chat.say(PHONES["member_only"], "approve:quote_test:44")[0] and len(calls) == 1
        assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "committee_command")) == 1
    finally:
        committee_commands._handlers.pop("quote_test", None)


def test_warning_letter_is_approved_from_whatsapp_only_by_an_allowed_member(db, chat, world):
    case = m.DebtCase(building_id=world.building.id, unit_id=world.units["4"].id, stage=m.DebtStage.PERSONAL,
                      opened_at=MONDAY_NOON - timedelta(days=50), total_agorot=70_000)
    db.add(case)
    db.flush()
    items = debt.overdue_items(db, case.unit_id, timeutil.local_today())
    action = debt._stage_prepare_warning_letter(db, case, items, timeutil.utcnow())
    case.stage = m.DebtStage.WARNING_LETTER
    db.commit()
    chat.say(PHONES["other_building"], f"אשר מכתב {action.id}")
    assert db.get(m.DebtAction, action.id).approved_by_person_id is None
    chat.say(PHONES["owner2"], f"אשר מכתב {action.id}")
    db.expire_all()
    assert db.get(m.DebtAction, action.id).approved_by_person_id is None, "a resident cannot approve"
    assert "לא יישלח" in chat.say(PHONES["treasurer"], f"דחה מכתב {action.id}")[0]
    db.expire_all()
    assert db.get(m.DebtAction, action.id).approved_by_person_id is None
    sent = chat.say_all(PHONES["chair"], f"אשר מכתב {action.id}")
    db.expire_all()
    assert db.get(m.DebtAction, action.id).approved_by_person_id == world.people["chair"].id
    assert any(to == PHONES["debtor"] for to, _ in sent), "the letter went to the owner of the unit"
    assert any(to == PHONES["chair"] and "אושר" in body for to, body in sent)


# ---- WhatsApp templates ----------------------------------------------------------------------------------------
REQUIRED_TEMPLATES = ["resident_welcome", "payment_request", "debt_reminder_1", "debt_reminder_2", "payment_receipt",
                      "ticket_update", "vendor_visit_confirmation", "committee_approval_request",
                      "building_maintenance_notice", "satisfaction_check", "committee_emergency_alert", "service_termination"]


def _templates() -> dict:
    data = json.loads((REPO / "app/agent/templates/whatsapp_templates.json").read_text(encoding="utf-8"))
    return {t["name"]: t for t in data["templates"]}


def test_templates_file_is_ready_for_submission():
    import re

    templates = _templates()
    assert len(templates) >= 12 and set(REQUIRED_TEMPLATES) <= set(templates)
    from app.billing import notify

    billing_names = {getattr(notify, name) for name in dir(notify) if name.startswith("T_")}
    assert billing_names <= set(templates), billing_names - set(templates)
    assert {handoff.OWNER_ALERT_TEMPLATE, "committee_verify_resident"} <= set(templates)
    for name, template in templates.items():
        assert re.fullmatch(r"[a-z0-9_]+", name) and template["category"] == "UTILITY" and template["language"] == "he"
        body = next(c for c in template["components"] if c["type"] == "BODY")
        text = body["text"]
        variables = set(re.findall(r"\{\{(\w+)\}\}", text))
        assert 20 < len(text) <= 1024, name
        assert not text.startswith("{{") and not text.rstrip().endswith("}}"), name
        assert not re.search(r"\}\}\s*\{\{", text), f"{name}: two variables in a row"
        assert "\n\n\n" not in text
        assert {e["param_name"] for e in body["example"]["body_text_named_params"]} == variables, name
        assert all(e["example"] for e in body["example"]["body_text_named_params"])
        for marketing in ("מבצע", "הנחה", "הצטרפו", "חינם", "פרסומת"):
            assert marketing not in text, f"{name} must stay a service message"
        for component in template["components"]:
            if component["type"] == "BUTTONS":
                assert all(b["type"] == "QUICK_REPLY" and len(b["text"]) <= 25 for b in component["buttons"])
        assert template["essential"] == messaging.is_essential("template", {"template": name}), name
    for name in ("resident_welcome", "payment_request", "debt_reminder_1", "ticket_update", "satisfaction_check"):
        text = next(c for c in templates[name]["components"] if c["type"] == "BODY")["text"]
        assert "אוטומטי" in text, f"{name}: says that the message is automatic"


def test_legal_wordings_are_used_verbatim():
    templates = _templates()

    def body(name):
        return next(c for c in templates[name]["components"] if c["type"] == "BODY")["text"]

    for name, section in (("debt_reminder_1", "reminder1"), ("debt_reminder_2", "reminder2"), ("debt_notice", "notice"),
                          ("debt_warning_letter", "warning_letter")):
        assert body(name) == documents.whatsapp_bodies(documents.get_section("debt-letters", section))[0]
    assert body("resident_welcome").startswith(documents.whatsapp_bodies(documents.get_section("privacy-notice", None))[0])
    assert "הסר" in body("resident_welcome") and "{{privacy_notice_url}}" in body("resident_welcome")


# ---- criterion 1: the terminal chat ------------------------------------------------------------------------------
def test_sim_chat_full_conversation(tmp_path):
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'sim.db'}", "VAR_DIR": str(tmp_path / "var"),
           "FILES_DIR": str(tmp_path / "files"), "PROVIDER_MODE": "mock", "APP_ENV": "development"}
    seed = subprocess.run([sys.executable, "scripts/seed_demo.py"], cwd=REPO, env=env, capture_output=True, text=True)
    assert seed.returncode == 0, seed.stderr
    script = "\n".join(["מה היתרה שלי?", "יתרה דירה 1", "אני רוצה קישור לתשלום דירה 2", "/img leak.jpg יש נזילה בלובי",
                        "מה הסטטוס של הקריאה?", "/who"]) + "\n"
    run = subprocess.run([sys.executable, "scripts/sim_chat.py", "--as", "0501234567"], cwd=REPO, env=env, input=script,
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    out = run.stdout
    assert "resident; name: דנה לוי; units: 1, 2" in out
    assert "לאיזו דירה הכוונה" in out                                   # two units: asks which
    assert "דירה 1: אין יתרה לתשלום" in out                             # balance
    assert "דירה 2" in out and ("/mock/pay/" in out or "אין כרגע יתרה לתשלום" in out)      # payment link
    assert "פתחתי קריאה מספר 5" in out and "התמונה ששלחת צורפה לקריאה" in out               # ticket with a photo
    # Edited by package 5 (docs/changes.md): by the time the resident asks, package 5 has already triaged the
    # ticket (the demo plumber's visit price is under the instant limit) and sent him the work order.
    assert "קריאה מספר 5 (אינסטלציה, בלובי): הועברה לבעל מקצוע" in out                      # status
    assert "בעל המקצוע: אינסטלציה מהירה" in out and "עדיין לא נקבע מועד הגעה" in out
    debtor = subprocess.run([sys.executable, "scripts/sim_chat.py", "--as", "050-1234515"], cwd=REPO, env=env,
                            input="כמה אני חייב?\nקישור\n", capture_output=True, text=True)
    assert "היתרה לתשלום היא 700.00 ₪" in debtor.stdout and "/mock/pay/" in debtor.stdout
    assert datetime.now().year >= 2026
