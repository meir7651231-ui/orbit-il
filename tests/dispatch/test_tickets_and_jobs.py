"""Criteria 8, 9 and 10 (duplicate reports, recurring tasks, the SLA watch), and the
timers around them: quote follow-up, committee follow-up, visit reminders, the licence
watch, the vendor rating, and what the resident agent and package 6 read.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.agent import events
from app.core import messaging, scheduler, timeutil
from app.core import models as m
from app.dispatch import approvals, jobs, notify, quotes, recurring, sla, tickets, vendor_quality
from tests.agent.conftest import PHONES
from tests.conftest import REPO
from tests.dispatch.conftest import VENDOR_PHONES

S = m.TicketStatus


# ---- criterion 8: two reports of the same fault within 48 hours become one ticket ------------------------
def test_two_reports_within_48_hours_are_merged_into_one_ticket_with_two_reporters(flow, db, world):
    flow.say("owner2", "יש נזילה בלובי, צריך החלפת צינור", "one.jpg")
    first = flow.ticket()
    flow.advance(hours=20)
    before = flow.last_outbox_id()
    reply = flow.say("debtor", "נזילה מהתקרה בלובי ליד הדלת", "two.jpg")[0]
    second = flow.ticket()
    assert second.id != first.id and "פתחתי קריאה" in reply
    first = flow.ticket(first.id)
    assert (second.status, second.parent_ticket_id) == (S.CANCELLED, first.id)
    assert tickets.last_event(db, second.id, "cancelled").data_json == {"from": "new", "reason": "merged", "merged_into": first.id}
    assert tickets.reporter_ids(db, first) == [world.people["owner2"].id, world.people["debtor"].id]
    added = tickets.last_event(db, first.id, "report_added")
    assert added.actor == f"person:{world.people['debtor'].id}" and added.data_json["merged_ticket_id"] == second.id
    assert tickets.photos(db, first) == ["one.jpg", "two.jpg"]
    open_now = tickets.open_tickets(db, world.building.id)
    assert [t.id for t in open_now] == [first.id], "one open ticket"
    assert len(quotes.of_ticket(db, first.id)) == 1 and quotes.of_ticket(db, second.id) == []
    assert not any(to == VENDOR_PHONES["plumber"] for to in
                   db.scalars(select(m.Outbox.to_phone).where(m.Outbox.id > before))), "the vendor is not asked twice"

    # both reporters see the ticket in "status", and both get the updates
    status = flow.say("debtor", "מה הסטטוס?")[0]
    assert f"קריאה מספר {first.id}" in status
    assert f"הדיווח צורף לקריאה מספר {first.id}" in flow.say("debtor", f"מה הסטטוס של קריאה {second.id}")[0]
    flow.say("plumber", "1200 כולל מעמ")
    flow.say("chair", f"אשר קריאה {first.id}")
    flow.say("plumber", "מחר ב-10")
    for who in ("owner2", "debtor"):
        assert any("נקבע ביקור" in text for text in flow.sent_to(who)), who
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    for who in ("owner2", "debtor"):
        assert any("האם התקלה טופלה?" in text for text in flow.sent_to(who)), who
    flow.say("debtor", "כן")                                  # either reporter may confirm
    assert flow.ticket(first.id).status == S.VERIFIED


@pytest.mark.parametrize("second_text,hours,merged", [
    ("נזילה בלובי", 47, True),
    ("נזילה בלובי", 49, False),                               # outside the 48-hour window
    ("יש נזילה בחדר מדרגות קומה 3", 1, False),                # another place
    ("המנורה בלובי לא עובדת", 1, False),                      # another category
])
def test_duplicate_rule(flow, db, world, second_text, hours, merged):
    flow.say("owner2", "יש נזילה בלובי")
    first = flow.ticket()
    flow.advance(hours=hours)
    flow.say("debtor", second_text)
    second = flow.ticket()
    assert second.id != first.id
    assert (second.parent_ticket_id == first.id) is merged
    assert len(tickets.open_tickets(db, world.building.id)) == (1 if merged else 2)


def test_a_closed_ticket_is_not_a_merge_target(flow, db, world):
    flow.say("owner2", "יש נזילה בלובי")
    first = flow.ticket()
    tickets.cancel(db, first.id, world.people["chair"].id, "טעות")
    db.commit()
    flow.say("debtor", "נזילה בלובי")
    assert flow.ticket().parent_ticket_id is None


def test_second_emergency_report_joins_the_first_and_nobody_is_called_twice(flow, db, world, voice):
    voice.set_script({VENDOR_PHONES["plumber"]: {"answered": True, "digits": "1"}})
    flow.at(datetime(2026, 12, 8, 2, 0))
    flow.say("owner2", "הצפה בחניון, מים בכל מקום")
    first = flow.ticket()
    flow.advance(minutes=4)
    reply = flow.say("debtor", "הצפה גדולה בחניון!!")
    second = flow.ticket()
    assert "קריאת חירום מספר" in reply[0]
    assert second.parent_ticket_id == first.id and second.status == S.CANCELLED
    assert len(voice.calls) == 1 and db.scalar(select(func.count()).select_from(m.EmergencyDispatch)) == 2
    assert tickets.reporter_ids(db, flow.ticket(first.id)) == [world.people["owner2"].id, world.people["debtor"].id]
    assert "דיווח נוסף מדייר אחר" in flow.sent_to("plumber")[-1]


# ---- criterion 9: a recurring task opens a ticket on its day; next_due moves after closing ------------------
def test_recurring_task_opens_on_time_and_next_due_moves_after_closing(flow, db, world):
    task = db.scalars(select(m.RecurringTask)).one()           # gardening, weekly, due 15.12.2026, contract vendor
    assert (task.next_due, task.rrule) == (date(2026, 12, 15), "FREQ=WEEKLY")
    flow.at(datetime(2026, 12, 14, 7, 0))
    assert flow.job("recurring_tasks_open") == [], "not before its day"
    flow.at(datetime(2026, 12, 15, 7, 0))
    opened = flow.job("recurring_tasks_open")
    assert len(opened) == 1
    ticket = flow.ticket(opened[0])
    assert (ticket.category, ticket.status, ticket.assigned_vendor_id, ticket.reporter_person_id, ticket.approved_agorot) == (
        "gardening", S.SCHEDULED, world.vendors["gardener"].id, None, 0)
    assert timeutil.to_local(ticket.scheduled_for).date() == date(2026, 12, 15)
    assert recurring.task_id_of(db, ticket) == task.id
    order = flow.outbox("gardener")[-1]
    assert "משימה תקופתית" in order.payload_json["params"]["text"] and order.status == m.OutboxStatus.QUEUED, \
        "07:00 is before the sending window: the order waits for 08:00"
    assert flow.job("recurring_tasks_open") == [], "no second ticket while the first is open"
    flow.at(datetime(2026, 12, 16, 7, 0))
    assert flow.job("recurring_tasks_open") == []
    db.refresh(task)
    assert task.next_due == date(2026, 12, 15), "next_due moves only when the work is closed"

    flow.at(datetime(2026, 12, 16, 14, 0))
    assert "חשבונית" not in flow.say("gardener", "בוצע", "garden.jpg")[0]
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.CLOSED, "nobody reported it, so the vendor's report closes it; contract work needs no invoice"
    db.refresh(task)
    assert (task.next_due, task.last_done_ticket_id) == (date(2026, 12, 22), ticket.id)
    assert db.scalar(select(func.count()).select_from(m.Expense).where(m.Expense.ticket_id == ticket.id)) == 0

    flow.at(datetime(2026, 12, 22, 7, 0))
    assert len(flow.job("recurring_tasks_open")) == 1, "and the next round opens on its day"


def test_recurring_job_is_idempotent_through_the_scheduler(flow, db, world):
    flow.at(datetime(2026, 12, 15, 7, 0))
    assert scheduler.run_scheduled("recurring_tasks_open", timeutil.utcnow()) is True
    assert scheduler.run_scheduled("recurring_tasks_open", timeutil.utcnow()) is False
    db.rollback()
    assert db.scalar(select(func.count()).select_from(m.Ticket)) == 1


def test_recurring_task_without_a_contract_is_triaged_by_the_limits(flow, db, world):
    db.add(m.RecurringTask(building_id=world.building.id, title="בדיקה תקופתית למעלית", trade=m.Trade.ELEVATOR,
                           vendor_id=world.vendors["elevator"].id, rrule="FREQ=MONTHLY;INTERVAL=6", next_due=date(2026, 12, 7)))
    db.commit()
    opened = flow.job("recurring_tasks_open")
    ticket = flow.ticket(opened[0])
    assert ticket.category == "elevator" and ticket.status == S.AWAITING_QUOTES, "no contract and no price: a quote is asked"


@pytest.mark.parametrize("rule,after,expected", [
    ("FREQ=DAILY", date(2026, 12, 7), date(2026, 12, 8)),
    ("FREQ=WEEKLY", date(2026, 12, 15), date(2026, 12, 22)),
    ("FREQ=WEEKLY;BYDAY=SU,WE", date(2026, 12, 6), date(2026, 12, 9)),            # Sunday -> Wednesday
    ("FREQ=WEEKLY;BYDAY=SU,WE", date(2026, 12, 9), date(2026, 12, 13)),           # Wednesday -> next Sunday
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=TU", date(2026, 12, 8), date(2026, 12, 22)),
    ("FREQ=MONTHLY;INTERVAL=6", date(2026, 8, 31), date(2027, 2, 28)),
    ("FREQ=YEARLY", date(2028, 2, 29), date(2029, 2, 28)),
])
def test_rule_dates(rule, after, expected):
    assert recurring.next_occurrence(rule, after) == expected


def test_next_due_skips_dates_that_already_passed_and_bad_rules_are_reported(flow, db, world):
    assert recurring.next_due_after("FREQ=WEEKLY", date(2026, 12, 1), date(2026, 12, 20)) == date(2026, 12, 22)
    with pytest.raises(recurring.RuleError):
        recurring.parse_rule("FREQ=HOURLY")
    task = db.scalars(select(m.RecurringTask)).one()
    task.rrule, task.next_due = "FREQ=SOMETIMES", date(2026, 12, 7)
    db.commit()
    assert flow.job("recurring_tasks_open") == []
    assert any("כלל החזרה אינו נתמך" in text for text in flow.sent_to("admin"))


# ---- criterion 10: 7 days (normal) or 48 hours (urgent) open -> escalated ------------------------------------
def test_normal_ticket_open_for_7_days_is_escalated(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    assert ticket.urgency == m.TicketUrgency.NORMAL and sla.deadline(ticket) == timeutil.ensure_utc(ticket.opened_at) + timedelta(days=7)
    flow.at(datetime(2026, 12, 14, 11, 0))                     # 6 days 23 hours
    assert sla.watch(db) == []
    flow.at(datetime(2026, 12, 14, 12, 0))                     # 7 days
    result = flow.job("ticket_sla_watch")
    assert result["escalated"] == [ticket.id]
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and tickets.last_event(db, ticket.id, "escalated").data_json["reason"] == "sla"
    assert sum("פתוחה מעבר ליעד" in text for text in flow.sent_to("admin")) == 1
    assert flow.job("ticket_sla_watch")["escalated"] == [], "once"
    # the work goes on from where it was
    assert tickets.stage(db, ticket) == S.AWAITING_QUOTES


def test_urgent_ticket_open_for_48_hours_is_escalated(flow, db, world):
    flow.say("owner2", "דחוף! יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    assert ticket.urgency == m.TicketUrgency.URGENT
    flow.say("plumber", "1200 כולל מעמ")
    flow.say("chair", f"אשר קריאה {ticket.id}")
    flow.say("plumber", "מחרתיים ב-9")
    flow.at(datetime(2026, 12, 9, 11, 59))
    assert sla.watch(db) == []
    flow.at(datetime(2026, 12, 9, 12, 0))
    assert sla.watch(db) == [ticket.id]
    db.commit()
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and tickets.stage(db, ticket) == S.SCHEDULED
    alert = flow.sent_to("admin")[-1]
    assert "דחופה" in alert and "אינסטלציה מהירה" in alert
    # the vendor finishes: the escalated ticket moves on normally
    flow.say("plumber", "בוצע")
    assert flow.ticket(ticket.id).status == S.DONE_BY_VENDOR


def test_closed_and_cancelled_tickets_are_never_escalated(flow, db, world):
    for status in (S.CLOSED, S.CANCELLED):
        db.add(m.Ticket(building_id=world.building.id, category="plumbing", description="ישן", status=status,
                        opened_at=timeutil.utcnow() - timedelta(days=30)))
    db.commit()
    assert sla.watch(db) == []


# ---- follow-ups ------------------------------------------------------------------------------------------
def test_quote_reminder_after_24_hours_and_no_response_after_48(flow, db, world):
    flow.say("owner2", "נזילה בחניון, צריך החלפת קו ראשי")
    ticket = flow.ticket()
    flow.say("plumber", "4800 כולל מעמ")
    flow.advance(hours=23)
    assert flow.job("quote_followups") == {"reminded": 0, "no_response": 0}
    flow.advance(hours=1)                                      # Tuesday 12:00
    assert flow.job("quote_followups") == {"reminded": 2, "no_response": 0}
    assert "תזכורת" in flow.sent_to("plumber2")[-1] and "תזכורת" in flow.sent_to("plumber3")[-1]
    assert not any("תזכורת" in text for text in flow.sent_to("plumber")), "the vendor who answered is not reminded"
    assert flow.job("quote_followups")["reminded"] == 0, "one reminder"
    flow.say("plumber2", "5200 כולל מעמ")
    flow.advance(hours=24)
    assert flow.job("quote_followups") == {"reminded": 0, "no_response": 1}
    statuses = {db.get(m.Vendor, q.vendor_id).name: q.status.value for q in quotes.of_ticket(db, ticket.id)}
    assert statuses == {"אינסטלציה מהירה": "received", "שרברב השרון": "received", "צנרת פלוס": "no_response"}
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.AWAITING_APPROVAL
    request = flow.sent_to("chair")[0]
    assert "התקבלו 2 הצעות מתוך 3" in request and "צנרת פלוס: לא התקבלה הצעה" in request


def test_no_quote_at_all_escalates_to_the_owner(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.advance(hours=48)
    flow.job("quote_followups")
    assert flow.ticket(ticket.id).status == S.ESCALATED
    assert any("לא התקבלה אף הצעת מחיר" in text for text in flow.sent_to("admin"))


def test_committee_silence_reminder_24h_everyone_48h_owner_96h(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    flow.advance(hours=23)
    assert approvals.followups(db) == {"reminded": 0, "widened": 0, "owner": 0}
    flow.advance(hours=1)
    assert flow.job("ticket_sla_watch")["approvals"]["reminded"] == 1
    assert "תזכורת: ממתינה לאישור" in flow.sent_to("chair")[-1] and flow.sent_to("member_only") == []
    flow.advance(hours=24)
    assert flow.job("ticket_sla_watch")["approvals"]["widened"] == 1
    assert "עדיין לא התקבלה החלטה" in flow.sent_to("member_only")[-1], "after 48 hours every committee member is asked"
    flow.advance(hours=48)
    assert flow.job("ticket_sla_watch")["approvals"]["owner"] == 1
    assert any("96 שעות" in text for text in flow.sent_to("admin"))
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and ticket.approved_by_person_id is None
    assert not any("הזמנת עבודה" in text for text in flow.sent_to("plumber")), "silence is never an approval"
    # a late approval still works
    flow.say("treasurer", f"אשר קריאה {ticket.id}")
    assert flow.ticket(ticket.id).status == S.ASSIGNED


def test_visit_day_reminder_in_the_morning_and_done_request_in_the_evening(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.say("plumber", "מחר ב-10")
    flow.at(datetime(2026, 12, 7, 17, 30))
    assert sla.completion_requests(db) == 0, "the visit is tomorrow"
    flow.at(datetime(2026, 12, 8, 7, 30))
    assert flow.job("vendor_day_reminders")["reminders"] == 1
    reminder = flow.outbox("plumber")[-1]
    assert "תזכורת לביקור" in reminder.payload_json["params"]["text"] and "בשעה 10:00" in reminder.payload_json["params"]["text"]
    assert reminder.status == m.OutboxStatus.QUEUED, "07:30: the reminder leaves at 08:00"
    assert flow.job("vendor_day_reminders")["reminders"] == 0
    flow.at(datetime(2026, 12, 8, 16, 5))
    assert flow.job("ticket_sla_watch")["completion_requests"] == 0
    flow.at(datetime(2026, 12, 8, 17, 5))
    assert flow.job("ticket_sla_watch")["completion_requests"] == 1
    assert "האם הטיפול בקריאה" in flow.sent_to("plumber")[-1]
    assert flow.job("ticket_sla_watch")["completion_requests"] == 0, "once a day"
    assert flow.ticket(ticket.id).status == S.SCHEDULED


def test_vendor_who_names_no_date_reminder_then_owner(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.advance(hours=24)
    assert flow.job("ticket_sla_watch")["work_orders"] == {"reminded": 1, "owner": 0}
    assert "עדיין לא קיבלנו מועד הגעה" in flow.sent_to("plumber")[-1]
    flow.advance(hours=24)
    assert flow.job("ticket_sla_watch")["work_orders"] == {"reminded": 0, "owner": 1}
    assert flow.ticket(ticket.id).status == S.ESCALATED
    assert any("לא קבע מועד" in text for text in flow.sent_to("admin"))


# ---- vendors: rating and documents ---------------------------------------------------------------------------
def test_rating_after_closing_counts_reopens_lateness_and_silence(flow, db, world):
    plumber = world.vendors["plumber"]
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.say("plumber", "מחר ב-10")
    flow.advance(days=3)                                       # finished two days after the scheduled day
    flow.say("plumber", "בוצע")
    flow.say("plumber", "חשבונית 12, 200 שקל", "inv.pdf")
    flow.say("owner2", "כן")
    assert flow.ticket(ticket.id).status == S.CLOSED
    db.refresh(plumber)
    figures = vendor_quality.performance(db, plumber.id, world.building.id)
    assert (figures["tickets_closed"], figures["late"], figures["reopened"], figures["on_time_rate"]) == (1, 1, 0, 0.0)
    assert figures["total_invoiced_agorot"] == 20_000 and figures["avg_hours_to_close"] == pytest.approx(72.0)
    assert plumber.rating == 3.5, "5.0 - 1.5 for a late job"
    assert tickets.last_event(db, ticket.id, "vendor_rated").data_json["rating"] == 3.5
    rows = vendor_quality.building_vendors(db, world.building.id)
    mine = next(r for r in rows if r["vendor_id"] == plumber.id)
    assert mine["is_on_call"] and mine["is_default"] and not mine["has_contract"]
    assert next(r for r in rows if r["name"] == "גן ירוק גינון")["has_contract"]


def test_weekly_licence_and_insurance_watch(flow, db, world):
    world.vendors["plumber"].license_expiry = date(2026, 12, 20)        # expires in 13 days
    world.vendors["plumber"].insurance_expiry = date(2027, 6, 1)
    world.vendors["electrician"].insurance_expiry = date(2026, 12, 1)   # expired
    world.vendors["plumber2"].insurance_expiry = date(2027, 3, 1)       # fine
    db.commit()
    findings = flow.job("vendor_license_expiry_watch")
    by_vendor = {(f["name"], f["kind"]): f["state"] for f in findings}
    assert by_vendor[("אינסטלציה מהירה", "license")] == "expiring" and by_vendor[("אור חשמל", "insurance")] == "expired"
    assert ("שרברב השרון", "insurance") not in by_vendor and ("אינסטלציה מהירה", "insurance") not in by_vendor
    assert by_vendor[("גן ירוק גינון", "insurance")] == "missing", "a linked vendor with no insurance date is reported"
    assert "יפוג בתאריך 20.12.2026" in flow.sent_to("plumber")[-1]
    assert "לא נוכל להפנות אליך עבודות" in flow.sent_to("electrician")[-1]
    summary = flow.sent_to("admin")[-1]
    assert "אינסטלציה מהירה" in summary and "אור חשמל" in summary
    assert not vendor_quality.is_eligible(world.vendors["electrician"]) and vendor_quality.is_eligible(world.vendors["plumber"])


# ---- what the resident agent reads (docs/wp4-handoff.md) ----------------------------------------------------------
def test_status_and_schedule_providers_are_registered_and_truthful(flow, db, world):
    assert events.ticket_status_provider() is jobs.ticket_status and events.schedule_provider() is recurring.schedule
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    status = flow.say("owner2", "מה הסטטוס?")[0]
    assert "ממתינה להצעות מחיר" in status and "עדיין לא נקבע מועד הגעה" in status, "no arrival time is invented"
    flow.say("plumber", "1200 כולל מעמ")
    assert "ממתינה לאישור הנציגות" in flow.say("owner2", "מה הסטטוס?")[0]
    flow.say("chair", f"אשר קריאה {ticket.id}")
    status = flow.say("owner2", "מה הסטטוס?")[0]
    assert "בעל המקצוע: אינסטלציה מהירה" in status and "עדיין לא נקבע מועד הגעה" in status
    flow.say("plumber", "יום חמישי בבוקר")
    status = flow.say("owner2", "מה הסטטוס?")[0]
    assert "הגעה משוערת: יום חמישי, 10.12.2026" in status and "בשעה" not in status, "a day without an hour stays a day"
    flow.say("plumber", "שינוי: מחר ב-14:00")
    assert "מועד מתוכנן: יום שלישי, 8.12.2026, בשעה 14:00" in flow.say("owner2", "מה הסטטוס?")[0]
    assert jobs.ticket_status(db, 999_999) == {}

    schedule = flow.say("owner2", "מתי מגיע הגנן?")[0]
    assert "גינון" in schedule and "15.12.2026" in schedule and "גן ירוק גינון" in schedule


# ---- wiring -------------------------------------------------------------------------------------------------
def test_jobs_and_handlers_are_registered(db):
    registered = scheduler.registered_jobs()
    for name in ("ticket_sla_watch", "quote_followups", "recurring_tasks_open", "vendor_day_reminders",
                 "vendor_license_expiry_watch", "emergency_escalation_watch"):
        assert name in registered and name in scheduler.SPECS, name
    assert scheduler.SPECS["emergency_escalation_watch"].cron == {"minute": "*"}
    assert scheduler.SPECS["emergency_escalation_watch"].key is None
    assert events.ticket_opened_handlers and events.emergency_reported_handlers and events.vendor_message_handlers
    assert events.resident_message_handlers and events.ticket_updated_handlers
    from app.agent import committee_commands
    from app.core import hooks

    assert {"ticket", "quote", "expense"} <= set(committee_commands.registered_kinds())
    assert hooks.voice_result_handlers
    assert scheduler.run_scheduled("emergency_escalation_watch") is True and scheduler.run_scheduled("quote_followups") is True
    db.rollback()


def test_every_template_the_package_sends_is_in_the_templates_file_and_marked_right():
    data = json.loads((REPO / "app/agent/templates/whatsapp_templates.json").read_text(encoding="utf-8"))
    templates = {t["name"]: t for t in data["templates"]}
    sent = {value for name, value in vars(notify).items() if name.startswith("T_")}
    assert len(sent) == 13 and sent <= set(templates), sent - set(templates)
    for name in sent:
        expected = name.startswith(("vendor_q", "vendor_w", "vendor_c", "vendor_e", "vendor_d", "vendor_visit_reminder", "committee_"))
        assert templates[name]["essential"] is expected, name
        assert messaging.is_essential("template", {"template": name}) is expected, name
    for name in ("ticket_update", "vendor_visit_confirmation", "satisfaction_check"):
        assert templates[name]["essential"] is False, "updates to residents respect 'הסר'"


def test_package_files_of_the_plan_exist():
    base = REPO / "app" / "dispatch"
    for name in ("tickets.py", "triage.py", "vendor_agent.py", "quotes.py", "approvals.py", "emergency.py", "recurring.py",
                 "vendor_quality.py", "sla.py", "jobs.py", "prompts/vendor_system.md", "static/audio/emergency_he.mp3",
                 "static/audio/emergency_he.txt"):
        assert (base / name).is_file() and (base / name).stat().st_size > 0, name
    assert (base / "static/audio/emergency_he.mp3").read_bytes()[:2] == b"\xff\xfb", "an MPEG audio frame header"
    assert "הקש 1" in (base / "static/audio/emergency_he.txt").read_text(encoding="utf-8")
    assert (REPO / "docs" / "wp5-handoff.md").is_file()


# ---- figures for package 6 ------------------------------------------------------------------------------------
def test_overview_and_monthly_stats_for_the_dashboard(flow, db, world, voice):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    done = flow.ticket()
    flow.say("plumber", "מחר ב-10")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("plumber", "חשבונית 12, 200 שקל", "inv.pdf")
    flow.say("owner2", "כן")
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    waiting = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    voice.set_script({VENDOR_PHONES["elevator"]: {"answered": True, "digits": "1"}})
    flow.say("debtor", "אני תקוע במעלית")
    overview = sla.overview(db, world.building.id)
    assert overview["open"] == 2 and overview["awaiting_approval"] == 1 and overview["overdue"] == 0
    assert {row["ticket_id"] for row in overview["tickets"]} == {waiting.id, flow.ticket().id}
    stats = sla.monthly_stats(db, world.building.id, "2026-12")
    assert (stats["opened"], stats["closed"]) == (3, 1) and stats["avg_hours_to_close"] == pytest.approx(24.0)
    assert len(stats["emergencies"]) == 1 and stats["emergencies"][0]["minutes_to_accept"] == 0
    assert sla.monthly_stats(db, world.other.id, "2026-12")["opened"] == 0, "another building sees nothing"
    pending = approvals.pending(db, world.building.id)
    assert [row["ticket_id"] for row in pending["tickets"]] == [waiting.id]
    assert pending["tickets"][0]["comparison"]["rows"][0]["gross_agorot"] == 120_000
    assert [row["ticket_id"] for row in pending["expenses"]] == [done.id]
    view = tickets.view(db, waiting.id, world.building.id)
    assert view["status"] == "awaiting_approval" and view["reporters"][0]["name"] == "יוסי כהן"
    assert [e["type"] for e in view["timeline"]][:3] == ["opened", "triaged", "triage"]
    with pytest.raises(LookupError):
        tickets.view(db, waiting.id, world.other.id)
    assert recurring.overview(db, world.building.id)["upcoming"][0]["title"] == "גינון"
    assert PHONES["owner2"] not in json.dumps(overview, default=str), "no phone numbers in the overview"


# ---- timers count from the moment a message was really sent --------------------------------------------------
def test_followups_do_not_run_while_the_message_still_waits_for_the_sending_window(flow, db, world):
    flow.at(datetime(2026, 12, 11, 15, 0))                     # Friday 15:00: after the Shabbat-eve cut-off
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    order = flow.outbox("plumber")[0]
    assert ticket.status == S.ASSIGNED and order.status == m.OutboxStatus.QUEUED
    flow.at(datetime(2026, 12, 12, 16, 0))                     # Saturday: 25 hours later, nothing was sent yet
    assert sla.work_order_followups(db) == {"reminded": 0, "owner": 0}
    flow.at(datetime(2026, 12, 13, 8, 0))                      # Sunday 08:00: the order leaves
    flow.deliver()
    flow.at(datetime(2026, 12, 14, 7, 0))                      # 23 hours after it was sent
    assert sla.work_order_followups(db) == {"reminded": 0, "owner": 0}
    flow.at(datetime(2026, 12, 14, 8, 0))
    assert sla.work_order_followups(db) == {"reminded": 1, "owner": 0}


def test_contract_work_due_on_shabbat_moves_to_the_next_working_day(flow, db, world):
    task = db.scalars(select(m.RecurringTask)).one()
    task.next_due = date(2026, 12, 12)                         # a Saturday; the gardener does not work on Shabbat
    db.commit()
    flow.at(datetime(2026, 12, 12, 7, 0))
    opened = flow.job("recurring_tasks_open")
    ticket = flow.ticket(opened[0])
    assert timeutil.to_local(ticket.scheduled_for).date() == date(2026, 12, 13)
    assert "יום ראשון, 13.12.2026" in flow.outbox("gardener")[-1].payload_json["params"]["text"]
    flow.at(datetime(2026, 12, 13, 13, 0))
    reply = flow.say("gardener", "בוצע")[0]
    assert "הדייר שדיווח" not in reply, "nobody reported a recurring task"
    assert vendor_quality.performance(db, world.vendors["gardener"].id)["late"] == 0
    db.refresh(task)
    assert task.next_due == date(2026, 12, 19), "the rule keeps counting from the due day, not from the day it was done"
