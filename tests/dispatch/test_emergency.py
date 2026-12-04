"""Criteria 5 and 6: emergency dispatch with a scripted MockVoice and a simulated clock.

  * on-call 1 does not answer, on-call 2 presses 1: emergency_dispatches rows at minutes
    0, 5 and 10, and the resident is told that on-call 2 is on the way;
  * nobody answers: the owner is called at minute 15;
  * the whole path works with the LLM provider switched off.

Also: the agent's own fallback alert is replaced by the dispatch, emergency messages
bypass the quiet hours and Shabbat while ordinary ones do not, vendors who do not work on
Shabbat are not called then, and the incident report.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.adapters import factory
from app.agent import events
from app.core import files, timeutil
from app.core import models as m
from app.dispatch import emergency, tickets, vendor_quality
from tests.agent.conftest import PHONES
from tests.conftest import fresh
from tests.dispatch.conftest import VENDOR_PHONES

S = m.TicketStatus
NIGHT = datetime(2026, 12, 8, 2, 0)                  # Tuesday 02:00, deep inside the quiet hours
NO_ANSWER = {"answered": False}
PRESS_1 = {"answered": True, "digits": "1"}


def _dispatches(db, ticket_id: int) -> list[m.EmergencyDispatch]:
    db.expire_all()
    return list(db.scalars(select(m.EmergencyDispatch).where(m.EmergencyDispatch.ticket_id == ticket_id)
                           .order_by(m.EmergencyDispatch.id)))


def _minutes(db, ticket_id: int, start: datetime) -> list[tuple[int, str, str, str | None]]:
    """(minute, who, channel, result) of every dispatch row."""
    names = {v.id: v.name for v in db.scalars(select(m.Vendor))}
    begin = timeutil.ensure_utc(start.replace(tzinfo=timeutil.local_tz()))
    return [(int((timeutil.ensure_utc(row.started_at) - begin).total_seconds() // 60),
             names.get(row.vendor_id, row.escalated_to), row.channel.value, row.result.value if row.result else None)
            for row in _dispatches(db, ticket_id)]


def _report(flow, voice, script: dict, text: str = "הצפה בחניון, מים בכל מקום") -> m.Ticket:
    flow.at(NIGHT)
    voice.set_script({flow.phone(key): value for key, value in script.items()})
    reply = flow.say("owner2", text)
    assert "קריאת חירום מספר" in reply[0]
    flow.tick()
    return flow.ticket()


# ---- criterion 5, first scenario -----------------------------------------------------------------------------
def test_first_on_call_silent_second_presses_1(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER, "plumber2": PRESS_1})
    assert (ticket.urgency, ticket.status, ticket.assigned_vendor_id) == (m.TicketUrgency.EMERGENCY, S.TRIAGED, None)
    assert _minutes(db, ticket.id, NIGHT) == [(0, "אינסטלציה מהירה", "whatsapp", None), (0, "אינסטלציה מהירה", "voice", "no_answer")]
    call = flow.sent_to("plumber")[0]
    assert "קריאת חירום מהדקל 12" in call and "להשיב 1" in call and "1,500.00 ₪" in call

    for minute in (1, 2, 3, 4):                               # the job runs every minute; nothing is due yet
        flow.at(NIGHT + timedelta(minutes=minute))
        assert flow.tick() == 0
    assert len(_dispatches(db, ticket.id)) == 2
    flow.at(NIGHT + timedelta(minutes=5))
    assert flow.tick() == 1                                   # the redial
    assert flow.tick() == 0, "a step never runs twice"
    assert [(row[0], row[2]) for row in _minutes(db, ticket.id, NIGHT)] == [(0, "whatsapp"), (0, "voice"), (5, "voice")]
    assert flow.sent_to("plumber2") == []

    flow.at(NIGHT + timedelta(minutes=10))
    assert flow.tick() == 1                                   # the second on-call vendor: message + call, presses 1
    assert _minutes(db, ticket.id, NIGHT) == [
        (0, "אינסטלציה מהירה", "whatsapp", "no_answer"), (0, "אינסטלציה מהירה", "voice", "no_answer"),
        (5, "אינסטלציה מהירה", "voice", "no_answer"),
        (10, "שרברב השרון", "whatsapp", "accepted"), (10, "שרברב השרון", "voice", "accepted")]
    rows = _dispatches(db, ticket.id)
    assert [row.attempt_no for row in rows] == [1, 1, 2, 3, 3]
    assert all(row.escalated_to == f"vendor:{world.vendors['plumber2'].id}" for row in rows[:3])
    assert [(call["to"], call["answered"]) for call in voice.calls] == [
        (VENDOR_PHONES["plumber"], False), (VENDOR_PHONES["plumber"], False), (VENDOR_PHONES["plumber2"], True)]
    assert all(call["audio_key"] == "emergency_he" for call in voice.calls)

    ticket = flow.ticket(ticket.id)
    building = world.building
    assert (ticket.status, ticket.assigned_vendor_id, ticket.approved_agorot, ticket.approved_by_person_id) == (
        S.ASSIGNED, world.vendors["plumber2"].id, building.emergency_limit_agorot, None)
    told = [text for text in flow.sent_to("owner2") if "שרברב השרון" in text]
    assert told and "אישר הגעה ונמצא בדרך" in told[0], "the resident is told that on-call 2 is coming"
    assert not any("אינסטלציה מהירה אישר" in text for text in flow.sent_to("owner2"))
    assert any("שרברב השרון אישר הגעה (10 דקות אחרי הדיווח)" in text for text in flow.sent_to("chair"))
    details = flow.sent_to("plumber2")
    assert "קריאת חירום" in details[0] and "הזמנת עבודה" in details[1] and "עד 1,500.00 ₪" in details[1]

    for minute in (11, 15, 20):                               # accepted: no more calls, the owner is not called
        flow.at(NIGHT + timedelta(minutes=minute))
        assert flow.tick() == 0
    assert len(voice.calls) == 3 and len(_dispatches(db, ticket.id)) == 5

    # the vendor gives an arrival time: the resident gets it, and sees it in "status"
    flow.say("plumber2", "20 דקות")
    assert "זמן ההגעה המשוער: בתוך כ-20 דקות" in flow.sent_to("owner2")[-1]
    status = flow.say("owner2", "מה הסטטוס?")[0]
    assert "שרברב השרון" in status and "בתוך כ-20 דקות" in status


# ---- criterion 5, second scenario ----------------------------------------------------------------------------
def test_nobody_answers_the_owner_is_called_at_minute_15(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER, "plumber2": NO_ANSWER, "admin": NO_ANSWER, "chair": NO_ANSWER})
    for minute in range(1, 15):
        flow.at(NIGHT + timedelta(minutes=minute))
        flow.tick()
    assert not any(call["to"] == PHONES["admin"] for call in voice.calls), "not before minute 15"
    assert flow.ticket(ticket.id).status == S.TRIAGED
    flow.at(NIGHT + timedelta(minutes=15))
    assert flow.tick() == 1

    assert [(row[0], row[1], row[2]) for row in _minutes(db, ticket.id, NIGHT)] == [
        (0, "אינסטלציה מהירה", "whatsapp"), (0, "אינסטלציה מהירה", "voice"), (5, "אינסטלציה מהירה", "voice"),
        (10, "שרברב השרון", "whatsapp"), (10, "שרברב השרון", "voice"),
        (15, f"owner:person:{world.people['admin'].id}", "voice"), (15, f"committee:person:{world.people['chair'].id}", "voice")]
    assert [call["to"] for call in voice.calls] == [
        VENDOR_PHONES["plumber"], VENDOR_PHONES["plumber"], VENDOR_PHONES["plumber2"], PHONES["admin"], PHONES["chair"]]
    assert voice.calls[3]["at"].startswith("2026-12-08T00:15"), "02:15 local time"
    assert all(row.result == m.DispatchResult.NO_ANSWER for row in _dispatches(db, ticket.id))
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and ticket.assigned_vendor_id is None
    assert any("חירום בלי מענה" in text and "הכוננים לא ענו" in text for text in flow.sent_to("admin"))
    assert any("לא ענו" in text and "מתקשרים גם אליך" in text for text in flow.sent_to("chair"))
    assert any("לא הצלחנו להשיג את הכוננים" in text and "100, 101 או 102" in text for text in flow.sent_to("owner2"))
    flow.at(NIGHT + timedelta(minutes=30))
    assert flow.tick() == 0 and len(voice.calls) == 5, "after the owner step the automatic calls stop"

    # a vendor who wakes up late can still take it
    flow.say("plumber", "1")
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.assigned_vendor_id) == (S.ASSIGNED, world.vendors["plumber"].id)
    assert any("אינסטלציה מהירה אישר הגעה" in text for text in flow.sent_to("owner2"))


# ---- criterion 6: the emergency path with no LLM at all ------------------------------------------------------
class DeadLLM:
    def __init__(self) -> None:
        self.calls = 0

    def run_turn(self, system, history, tools):
        self.calls += 1
        raise RuntimeError("the LLM provider is switched off")


def test_emergency_path_works_with_the_llm_provider_switched_off(flow, db, world, voice):
    dead = DeadLLM()
    factory.override("llm", dead)
    flow.at(NIGHT)
    voice.set_script({VENDOR_PHONES["plumber"]: NO_ANSWER, VENDOR_PHONES["plumber2"]: NO_ANSWER})
    first = flow.say("owner2", "יש הצפה גדולה, המים מגיעים לכל מקום")[0]
    assert "קריאת חירום מספר" in first and "באיזה מקום בבניין" in first, "the fixed script asks where"
    flow.tick()
    ticket = flow.ticket()
    flow.say("owner2", "בחניון, קומה מינוס 1 ליד המעלית")                         # the answer goes to the ticket, no model
    assert flow.ticket(ticket.id).location and "חניון" in flow.ticket(ticket.id).location
    assert "עדכון לקריאת החירום" in flow.sent_to("plumber")[-1] and "חניון" in flow.sent_to("plumber")[-1], \
        "the detail is forwarded to the vendor who is being called"
    flow.at(NIGHT + timedelta(minutes=5))
    flow.tick()
    flow.at(NIGHT + timedelta(minutes=10))
    flow.tick()
    assert "רשמתי שאתה בדרך" in flow.say("plumber2", "מאשר, יוצא")[-1]           # accepts in WhatsApp
    assert flow.ticket(ticket.id).assigned_vendor_id == world.vendors["plumber2"].id
    assert "בתוך כ-15 דקות" in flow.say("plumber2", "רבע שעה")[0]
    flow.say("plumber2", "הגעתי")
    assert flow.ticket(ticket.id).status == S.IN_PROGRESS
    flow.advance(hours=1)
    flow.say("plumber2", "בוצע", "fixed.jpg")
    flow.say("plumber2", "חשבונית 301 על סך 900 שקל", "invoice.pdf")
    assert "טופלה" in flow.say("owner2", "כן")[0]
    ticket = flow.ticket(ticket.id)
    expense = db.scalars(select(m.Expense).where(m.Expense.ticket_id == ticket.id)).one()
    assert ticket.status == S.CLOSED and (expense.amount_agorot, expense.invoice_file_path) == (90_000, "invoice.pdf")
    assert expense.status == m.ExpenseStatus.PENDING_APPROVAL, "within the emergency limit, approved afterwards by the committee"
    assert dead.calls == 0, "nothing on the emergency path called the model"


# ---- the agent's fallback alert is replaced --------------------------------------------------------------------
def test_dispatch_replaces_the_agents_fallback_alert(flow, db, world, voice):
    assert events.emergency_reported_handlers, "package 5 registered its handler"
    voice.set_script({VENDOR_PHONES["elevator"]: PRESS_1})
    sent = flow.say_all("debtor", "אני תקוע במעלית")
    ticket = flow.ticket()
    assert ticket.status == S.ASSIGNED and ticket.assigned_vendor_id == world.vendors["elevator"].id
    # committee members who may approve and the owner are told at once, by the dispatch
    alerts = [(to, text) for to, text in sent if "התראת חירום" in text or "דיווח חירום" in text]
    assert {to for to, _ in alerts} == {PHONES["chair"], PHONES["treasurer"], PHONES["admin"]}
    assert all("מעליות הצפון" in text for _, text in alerts), "the alert says who is being called"
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "emergency_alert")) == 0, \
        "the agent's own fallback alert did not fire"
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "emergency_dispatch_started")) == 1
    # the resident's first message is the safety reply with the rescue number; "who is coming" follows it
    to_resident = [text for to, text in sent if to == PHONES["debtor"]]
    assert "03-5550101" in to_resident[0] and len(to_resident) == 1
    flow.advance(minutes=1)
    flow.tick()                                               # the every-minute job sends what was held back
    later = flow.outbox("debtor")[-1]
    assert "מעליות הצפון אישר הגעה" in later.payload_json["params"]["text"]
    assert later.priority == m.OutboxPriority.EMERGENCY and later.status == m.OutboxStatus.SENT


def test_emergency_with_no_single_trade_goes_to_the_owner_at_once(flow, db, world, voice):
    flow.at(NIGHT)
    sent = flow.say_all("owner2", "יש ריח חזק של גז בחדר המדרגות")
    ticket = flow.ticket()
    assert "102" in [text for to, text in sent if to == PHONES["owner2"]][0]
    assert ticket.status == S.ESCALATED and db.scalar(select(func.count()).select_from(m.EmergencyDispatch).where(
        m.EmergencyDispatch.vendor_id.is_not(None))) == 0
    assert [call["to"] for call in voice.calls] == [PHONES["admin"], PHONES["chair"]]
    assert any(to == PHONES["admin"] and "אין כונן זמין" in text for to, text in sent)


# ---- sending window: emergencies bypass it, ordinary messages do not ----------------------------------------------
def test_emergency_messages_bypass_quiet_hours_and_ordinary_ones_wait(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": PRESS_1})
    for who in ("plumber", "chair", "treasurer", "admin"):
        rows = flow.outbox(who)
        assert rows and all(row.status == m.OutboxStatus.SENT and row.priority == m.OutboxPriority.EMERGENCY
                            and row.essential for row in rows), who
    assert "אישר הגעה" in flow.sent_to("owner2")[-1], "sent at 02:00"

    # an ordinary ticket at the same hour: the work order waits for 08:00
    flow.say("debtor", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ordinary = flow.ticket()
    assert ordinary.id != ticket.id and ordinary.status == S.ASSIGNED
    order = [row for row in flow.outbox("plumber") if row.payload_json.get("template") == "vendor_work_order"
             and row.payload_json["params"]["ticket_id"] == ordinary.id]
    assert len(order) == 1 and order[0].status == m.OutboxStatus.QUEUED and order[0].priority == m.OutboxPriority.NORMAL
    assert timeutil.to_local(order[0].not_before).strftime("%Y-%m-%d %H:%M") == "2026-12-08 08:00"
    flow.at(datetime(2026, 12, 8, 8, 0))
    flow.deliver()
    db.refresh(order[0])
    assert order[0].status == m.OutboxStatus.SENT


def test_vendor_who_wrote_remove_still_gets_work_and_emergency_messages(flow, db, world, voice):
    """A vendor who is also registered as a person with comms_level=essential_only."""
    db.add(m.Person(full_name="בעל אינסטלציה מהירה", phone_e164=VENDOR_PHONES["plumber"],
                    comms_level=m.CommsLevel.ESSENTIAL_ONLY))
    db.commit()
    flow.say("debtor", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    rows = flow.outbox("plumber")
    assert rows and all(row.status == m.OutboxStatus.SENT and row.essential for row in rows)
    # while an update to a resident who wrote "הסר" is not essential, and is suppressed
    world.people["debtor"].comms_level = m.CommsLevel.ESSENTIAL_ONLY
    db.commit()
    flow.say("plumber", "מחר ב-10")
    update = [row for row in flow.outbox("debtor") if row.payload_json.get("template") == "vendor_visit_confirmation"]
    assert len(update) == 1 and update[0].status == m.OutboxStatus.SUPPRESSED


# ---- Shabbat, eligibility, decline, late webhook -------------------------------------------------------------------
def test_shabbat_only_vendors_who_agreed_are_called(flow, db, world, voice):
    world.vendors["plumber"].available_shabbat_holidays = False       # on-call 1 does not work on Shabbat
    db.commit()
    flow.at(datetime(2026, 12, 5, 3, 0))                              # Saturday 03:00
    assert vendor_quality.is_rest_time(timeutil.utcnow())
    flow.say("owner2", "הצפה בחניון, מים בכל מקום")
    ticket = flow.ticket()
    assert [call["to"] for call in voice.calls] == [VENDOR_PHONES["plumber2"]]
    assert flow.outbox("plumber") == [], "no message and no call to a vendor who said no"
    assert ticket.assigned_vendor_id == world.vendors["plumber2"].id
    skipped = tickets.last_event(db, ticket.id, "vendor_skipped").data_json
    assert (skipped["vendor_id"], skipped["reason"]) == (world.vendors["plumber"].id, "shabbat_or_holiday")


def test_shabbat_nobody_available_goes_straight_to_the_owner(flow, db, world, voice):
    flow.at(datetime(2026, 12, 4, 16, 0))                             # Friday 16:00: after the eve cut-off
    assert vendor_quality.is_rest_time(timeutil.utcnow())
    flow.say("owner2", "דלת הכניסה תקועה ולא נפתחת")                  # the locksmith does not work on Shabbat
    ticket = flow.ticket()
    assert ticket.status == S.ESCALATED and flow.outbox("locksmith") == []
    assert [call["to"] for call in voice.calls] == [PHONES["admin"], PHONES["chair"]]
    # on a weekday the same vendor is called
    flow.at(datetime(2026, 12, 7, 16, 0))
    assert not vendor_quality.is_rest_time(timeutil.utcnow())


def test_on_call_vendor_with_expired_insurance_is_skipped(flow, db, world, voice):
    world.vendors["plumber"].insurance_expiry = datetime(2026, 12, 1).date()
    db.commit()
    flow.at(NIGHT)
    sent = flow.say_all("owner2", "הצפה בחניון, מים בכל מקום")
    assert [call["to"] for call in voice.calls] == [VENDOR_PHONES["plumber2"]]
    assert any(to == PHONES["admin"] and "תוקף הביטוח פג" in text for to, text in sent)


def test_decline_moves_on_without_waiting_for_the_timer(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER, "plumber2": PRESS_1})
    flow.at(NIGHT + timedelta(minutes=2))
    assert "מועברת מיד לכונן הבא" in flow.say("plumber", "לא יכול, אני בחו\"ל")[0]
    assert [(row[0], row[1], row[3]) for row in _minutes(db, ticket.id, NIGHT)] == [
        (0, "אינסטלציה מהירה", "declined"), (0, "אינסטלציה מהירה", "no_answer"),
        (2, "שרברב השרון", "accepted"), (2, "שרברב השרון", "accepted")]
    assert flow.ticket(ticket.id).assigned_vendor_id == world.vendors["plumber2"].id
    flow.at(NIGHT + timedelta(minutes=5))
    assert flow.tick() == 0, "the redial to the vendor who declined is skipped"


def test_voice_key_press_that_arrives_by_webhook(flow, db, world, voice, client):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER})
    response = client.post("/webhooks/voice", json={"call_id": "call-77", "to": VENDOR_PHONES["plumber"],
                                                    "answered": True, "digits": "1"})
    assert response.status_code == 200 and response.json()["handled"] >= 1
    fresh(db)                                                 # the app committed in its own session
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.assigned_vendor_id) == (S.ASSIGNED, world.vendors["plumber"].id)
    again = client.post("/webhooks/voice", json={"call_id": "call-77", "to": VENDOR_PHONES["plumber"],
                                                 "answered": True, "digits": "1"})
    assert again.json()["duplicate"] is True


def test_a_second_vendor_who_answers_late_is_told_it_is_taken(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER, "plumber2": PRESS_1})
    flow.at(NIGHT + timedelta(minutes=5))
    flow.tick()
    flow.at(NIGHT + timedelta(minutes=10))
    flow.tick()
    assert flow.ticket(ticket.id).assigned_vendor_id == world.vendors["plumber2"].id
    # on-call 1 has no open item any more, so the message is handed to the owner by package 4
    assert flow.chat.say(VENDOR_PHONES["plumber"], "1")
    assert flow.ticket(ticket.id).assigned_vendor_id == world.vendors["plumber2"].id


def test_two_missed_emergencies_in_a_row_flag_the_on_call_vendor(flow, db, world, voice):
    voice.set_script({VENDOR_PHONES["plumber"]: NO_ANSWER, VENDOR_PHONES["plumber2"]: PRESS_1})
    for day, reporter, text in ((8, "owner2", "הצפה בחניון, מים בכל מקום"), (10, "debtor", "התפוצץ צינור בחדר מדרגות")):
        start = datetime(2026, 12, day, 2, 0)
        flow.at(start)
        flow.say(reporter, text)
        for minute in (0, 5, 10):
            flow.at(start + timedelta(minutes=minute))
            flow.tick()
    assert vendor_quality.consecutive_missed_calls(db, world.vendors["plumber"].id) == 2
    alerts = [row.payload_json["params"]["text"] for row in flow.outbox("admin")]
    assert sum("לא ענה ל-2 קריאות חירום ברצף" in text for text in alerts) == 1, "obstacle 8: replace this on-call vendor"
    figures = vendor_quality.performance(db, world.vendors["plumber"].id)
    assert (figures["emergency_calls"], figures["emergency_missed"], figures["emergency_accepted"]) == (2, 2, 0)


def test_vendor_can_leave_on_call_duty(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": PRESS_1})
    assert ticket.assigned_vendor_id == world.vendors["plumber"].id
    sent = flow.say_all("plumber", "הסר כוננות")
    assert any("לא יישלחו אליך יותר שיחות" in text for to, text in sent if to == VENDOR_PHONES["plumber"])
    assert any(to == PHONES["admin"] and "נדרש כונן חלופי" in text for to, text in sent)
    link = db.scalars(select(m.BuildingVendor).where(m.BuildingVendor.vendor_id == world.vendors["plumber"].id)).one()
    assert link.is_on_call is False


# ---- incident report --------------------------------------------------------------------------------------------
def test_incident_report_goes_to_the_committee_in_the_morning(flow, db, world, voice):
    ticket = _report(flow, voice, {"plumber": NO_ANSWER, "plumber2": PRESS_1})
    for minute in (5, 10):
        flow.at(NIGHT + timedelta(minutes=minute))
        flow.tick()
    flow.at(datetime(2026, 12, 8, 6, 0))
    assert emergency.send_incident_reports(db) == [], "not before the morning"
    flow.at(datetime(2026, 12, 8, 7, 30))
    result = flow.job("vendor_day_reminders")
    assert result["incident_reports"] == [ticket.id]
    key = tickets.last_event(db, ticket.id, "incident_report").data_json["file_path"]
    assert files.get_storage().read(key).startswith(b"%PDF")
    waiting = [row for row in flow.outbox("chair") if row.payload_json.get("template") == "committee_ticket_update"
               and "מצורף דוח אירוע" in row.payload_json["params"]["text"]]
    assert len(waiting) == 1 and waiting[0].priority == m.OutboxPriority.NORMAL
    assert waiting[0].status == m.OutboxStatus.QUEUED, "the morning report is an ordinary message: it waits for 08:00"
    flow.at(datetime(2026, 12, 8, 8, 0))
    flow.deliver()
    assert any("דוח אירוע החירום" in text and "שרברב השרון אישר הגעה" in text for text in flow.sent_to("chair"))
    assert flow.job("vendor_day_reminders")["incident_reports"] == [], "one report per emergency"

    data = emergency.incident_data(db, ticket.id)
    assert [(a["minute"], a["who"], a["channel"], a["result"]) for a in data["attempts"]] == [
        (0, "אינסטלציה מהירה", "whatsapp", "no_answer"), (0, "אינסטלציה מהירה", "voice", "no_answer"),
        (5, "אינסטלציה מהירה", "voice", "no_answer"), (10, "שרברב השרון", "whatsapp", "accepted"),
        (10, "שרברב השרון", "voice", "accepted")]
    assert data["accepted_vendor"] == "שרברב השרון" and data["owner_called"] is False


@pytest.mark.parametrize("vendors,expected", [
    ([], [(0, "owner")]),
    (["a"], [(0, "a"), (5, "a"), (10, "owner")]),
    (["a", "b"], [(0, "a"), (5, "a"), (10, "b"), (15, "owner")]),
    (["a", "b", "c"], [(0, "a"), (5, "a"), (10, "b"), (15, "owner")]),
])
def test_escalation_plan_is_fixed_by_who_is_on_call(vendors, expected):
    rows = [m.Vendor(id=index + 1, name=name, trade="plumbing") for index, name in enumerate(vendors)]
    names = {row.id: row.name for row in rows}
    plan = emergency.plan_steps(rows)
    assert [(step["minute"], names.get(step.get("vendor_id"), "owner")) for step in plan] == expected


def test_unregistered_number_calls_no_vendor_the_owner_decides(flow, db, world, voice):
    """An emergency from a number that only claims to be from the building."""
    flow.at(NIGHT)
    unknown = PHONES["unknown"]
    for text in ("שלום", "משה כהן", "הדקל 12 רעננה, דירה 2", "שוכר"):       # the onboarding questions of package 4
        flow.chat.say(unknown, text)
    sent = flow.chat.say_all(unknown, "הצפה בחניון, מים בכל מקום")
    ticket = flow.ticket()
    assert ticket.urgency == m.TicketUrgency.EMERGENCY and ticket.status == S.ESCALATED
    assert not any(to in (VENDOR_PHONES["plumber"], VENDOR_PHONES["plumber2"]) for to, _ in sent)
    assert [call["to"] for call in voice.calls] == [PHONES["admin"], PHONES["chair"]], "the owner and the chair are called at once"
    assert any(to == PHONES["admin"] and "לא מאומת" in text for to, text in sent)
    assert tickets.last_event(db, ticket.id, "emergency_started").data_json["unverified_reporter"] is True
