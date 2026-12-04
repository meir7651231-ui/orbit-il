"""The inspection calendar: time travel across due dates, Shabbat, idempotency, isolation."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core import models as m
from app.core import scheduler, timeutil
from app.dispatch import completion, tickets
from app.foresight import inspections
from tests.conftest import make_building, make_user


def at(day: date, hour: int = 7, minute: int = 15) -> datetime:
    return timeutil.local_to_utc(day, datetime.min.time().replace(hour=hour, minute=minute))


def go(day: date, hour: int = 7, minute: int = 15) -> datetime:
    moment = at(day, hour, minute)
    timeutil.set_clock(lambda: moment)
    return moment


def morning(day: date) -> None:
    """What the scheduler does every morning: 07:00 recurring tasks, 07:15 the calendar, and the outbox."""
    scheduler.run_scheduled("recurring_tasks_open", go(day, 7, 0))
    scheduler.run_scheduled("inspection_calendar_watch", go(day, 7, 15))
    scheduler.run_scheduled("outbox_dispatch", go(day, 9, 0))


@pytest.fixture
def world(db):
    a = make_building(db, "אלף", has_elevator=True)
    b = make_building(db, "בית")
    committee, admin = make_user(db, "committee", a, "ועד א"), make_user(db, "admin", None, "מנהל")
    lift = m.Vendor(name="מעליות בדיקה", trade="elevator", phone_e164="+972521110055", active=True)
    db.add(lift)
    db.flush()
    db.add(m.BuildingVendor(building_id=a.id, vendor_id=lift.id, trade="elevator", is_default=True,
                            contract_monthly_agorot=60_000, contract_end_date=date(2030, 1, 1)))
    db.commit()
    return {"a": a, "b": b, "committee": committee, "admin": admin, "lift": lift}


def row(db, building, key="elevator_examiner") -> m.BuildingInspection:
    return next(r for r in inspections.ensure(db, building) if r.type_key == key)


def texts(db, phone: str, sent_only: bool = False) -> list[str]:
    stmt = select(m.Outbox).where(m.Outbox.to_phone == phone).order_by(m.Outbox.id)
    return [(r.payload_json.get("params") or {}).get("text", "") for r in db.scalars(stmt) if not sent_only or r.status.value == "sent"]


def phone(db, user) -> str:
    return db.get(m.Person, user.person_id).phone_e164


def status(db, building, key="elevator_examiner") -> str:
    return next(r for r in inspections.calendar_of(db, building) if r["key"] == key)["status"]


# ---- the catalogue -------------------------------------------------------------------------
def test_catalogue_has_a_source_for_every_interval_and_nothing_is_marked_as_verified_by_a_lawyer():
    keys = {t.key for t in inspections.CATALOGUE}
    assert {"elevator_examiner", "fire_extinguishers", "fire_detection", "gas_system", "backflow_preventer", "electrical_inspection"} <= keys
    for kind in inspections.CATALOGUE:
        assert kind.verified_by_lawyer is False and kind.source and kind.confidence and 1 <= kind.interval_months <= 120
    by = inspections.TYPES
    assert (by["elevator_examiner"].interval_months, by["fire_extinguishers"].interval_months, by["gas_system"].interval_months) == (6, 12, 60)
    assert "לא נמצא במחקר מקור" in by["electrical_inspection"].source and by["electrical_inspection"].default_applicable is False


def test_a_building_with_no_dates_shows_unknown_never_valid(db, world):
    go(date(2027, 1, 4))
    calendar = inspections.calendar_of(db, world["a"])
    assert {r["status"] for r in calendar} <= {"unknown", "not_applicable"} and not any(r["status"] == "valid" for r in calendar)
    assert all(r["verified_by_lawyer"] is False for r in calendar)
    assert next(r for r in inspections.calendar_of(db, world["b"]) if r["key"] == "elevator_examiner")["status"] == "not_applicable", \
        "building B has no elevator"
    assert inspections.summary(db, world["a"])["counts"]["valid"] == 0
    assert db.scalar(select(func.count()).select_from(m.RecurringTask)) == 0, "no task without a date"


def test_missing_dates_are_reported_once_a_quarter_to_committee_and_owner(db, world):
    morning(date(2027, 1, 4))
    morning(date(2027, 1, 5))
    morning(date(2027, 2, 10))
    db.rollback()
    assert sum("לא הוזן תאריך הבדיקה האחרונה" in t for t in texts(db, phone(db, world["committee"]))) == 1
    morning(date(2027, 4, 6))
    db.rollback()
    assert sum("לא הוזן תאריך הבדיקה האחרונה" in t for t in texts(db, phone(db, world["committee"]))) == 2


def test_only_a_person_with_a_real_date_can_record_an_inspection(db, world):
    go(date(2027, 1, 4))
    inspection = row(db, world["a"])
    with pytest.raises(inspections.InspectionError):
        inspections.record_done(db, inspection, done_on=date(2027, 1, 5), certificate_file_path=None, person_id=world["committee"].person_id)
    with pytest.raises(inspections.InspectionError):
        inspections.record_done(db, inspection, done_on=date(2027, 1, 4), certificate_file_path=None, person_id=None)
    assert status(db, world["a"]) == "unknown"
    inspections.record_done(db, inspection, done_on=date(2026, 12, 1), certificate_file_path="buildings/1/inspections/cert.pdf",
                            person_id=world["committee"].person_id)
    db.commit()
    assert (inspection.last_done_on, inspection.next_due) == (date(2026, 12, 1), date(2027, 6, 1)) and status(db, world["a"]) == "valid"
    record = db.scalars(select(m.InspectionRecord)).one()
    assert record.recorded_by_person_id == world["committee"].person_id and record.certificate_file_path
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "inspection_recorded")) == 1
    older = inspections.record_done(db, inspection, done_on=date(2026, 6, 1), certificate_file_path=None, person_id=world["committee"].person_id)
    assert older.id and inspection.last_done_on == date(2026, 12, 1), "an older date is history, it does not move the calendar back"


# ---- time travel ---------------------------------------------------------------------------
def test_the_whole_cycle_reminder_ticket_certificate_overdue_and_only_a_date_makes_it_valid(db, world):
    a = world["a"]
    go(date(2026, 12, 2))
    inspection = row(db, a)
    inspections.configure(db, inspection, applicable=True, interval_months=None, vendor_id=world["lift"].id, notes="", person_id=world["admin"].person_id)
    inspections.record_done(db, inspection, done_on=date(2026, 12, 1), certificate_file_path="c1.pdf", person_id=world["committee"].person_id)
    for other in inspections.ensure(db, a):                      # keep the scene to one inspection
        if other.id != inspection.id:
            other.applicable = False
    db.commit()
    due = date(2027, 6, 1)                                       # a Tuesday
    task = db.get(m.RecurringTask, inspection.recurring_task_id)
    assert task.next_due == due - timedelta(days=14) and task.title.startswith("בדיקה תקופתית") and task.vendor_id == world["lift"].id
    committee, vendor = phone(db, world["committee"]), world["lift"].phone_e164

    # five months of quiet mornings
    for day in (date(2026, 12, 3), date(2027, 2, 1), date(2027, 5, 1)):
        morning(day)
    db.rollback()
    assert texts(db, committee) == [] and db.scalar(select(func.count()).select_from(m.Ticket)) == 0 and status(db, a) == "valid"

    # 30 days before: one reminder each to the committee and to the tradesperson, however many mornings pass
    for day in (date(2027, 5, 2), date(2027, 5, 3), date(2027, 5, 4)):
        morning(day)
    db.rollback()
    assert [("בעוד 30 ימים" in t) for t in texts(db, committee)] == [True] and status(db, a) == "due_soon"
    assert len(texts(db, vendor)) == 1 and "תזכורת" in texts(db, vendor)[0]

    # 14 days before: the existing recurring-task job opens the ticket, under the service contract
    morning(date(2027, 5, 17))
    morning(date(2027, 5, 18))
    db.rollback()
    ticket = db.scalars(select(m.Ticket)).one()
    assert ticket.building_id == a.id and ticket.assigned_vendor_id == world["lift"].id and ticket.status == m.TicketStatus.SCHEDULED
    assert next(r for r in inspections.calendar_of(db, a) if r["key"] == "elevator_examiner")["open_ticket_id"] == ticket.id

    # the vendor reports the work done: the calendar asks for the certificate, once, and stays "due"
    go(date(2027, 5, 25), 12, 0)
    completion.mark_done(db, ticket, world["lift"])
    db.commit()
    morning(date(2027, 5, 26))
    morning(date(2027, 5, 27))
    db.rollback()
    assert sum("להעלות את האישור" in t for t in texts(db, committee)) == 1 and sum("אישור הבדיקה החתום" in t for t in texts(db, vendor)) == 1
    db.refresh(inspection)
    assert inspection.awaiting_certificate_ticket_id == ticket.id and inspection.last_done_on == date(2026, 12, 1)
    assert status(db, a) == "due_soon", "reported done is not the same as a date a person entered"

    # the ticket closes (48 hours without an objection). Still not valid; the task is held so it cannot drift
    go(date(2027, 5, 28), 12, 0)
    completion.verify(db, ticket, how="timeout")
    completion.finalize(db, ticket)
    db.commit()
    assert ticket.status == m.TicketStatus.CLOSED
    morning(date(2027, 5, 30))
    db.rollback()
    db.refresh(task)
    assert task.paused is True and status(db, a) == "due_soon"

    # the due date passes with no date entered: overdue, the committee and the owner are told once
    morning(date(2027, 6, 1))
    assert status(db, a) == "due_soon"
    morning(date(2027, 6, 2))
    morning(date(2027, 6, 3))
    db.rollback()
    assert status(db, a) == "overdue"
    assert sum("עבר ולא הוזן תאריך" in t for t in texts(db, committee)) == 1
    assert sum("עבר ולא הוזן תאריך" in t for t in texts(db, phone(db, world["admin"]))) == 1
    assert db.scalar(select(func.count()).select_from(m.Ticket)) == 1, "no second ticket while the task is held"

    # a person enters the date and the certificate: valid again, the next cycle is planned
    go(date(2027, 6, 4), 10, 0)
    inspections.record_done(db, inspection, done_on=date(2027, 5, 25), certificate_file_path="c2.pdf", person_id=world["committee"].person_id)
    db.commit()
    db.refresh(task)
    assert status(db, a) == "valid" and inspection.next_due == date(2027, 11, 25) and inspection.awaiting_certificate_ticket_id is None
    assert (task.paused, task.next_due) == (False, date(2027, 11, 11))
    assert db.scalars(select(m.InspectionRecord).order_by(m.InspectionRecord.id.desc())).first().ticket_id == ticket.id
    before = db.scalar(select(func.count()).select_from(m.Outbox))
    morning(date(2027, 6, 5))
    db.rollback()
    assert db.scalar(select(func.count()).select_from(m.Outbox)) == before, "nothing more to say"


def test_a_reminder_that_falls_on_shabbat_or_a_holiday_waits_and_the_visit_moves_to_a_working_day(db, world):
    a = world["a"]
    go(date(2027, 1, 4))
    inspection = row(db, a)
    inspections.configure(db, inspection, applicable=True, interval_months=None, vendor_id=world["lift"].id, notes="", person_id=None)
    for other in inspections.ensure(db, a):
        if other.id != inspection.id:
            other.applicable = False
    # last inspection 31.10.2026 -> due 30.4.2027; the reminder day (31.3.2027) is fine, so choose dates that land on rest days:
    inspections.record_done(db, inspection, done_on=date(2026, 11, 1), certificate_file_path="c.pdf", person_id=world["committee"].person_id)
    db.commit()
    due = inspection.next_due
    assert due == date(2027, 5, 1) and due.weekday() == 5, "the due date is a Saturday"
    remind_day, open_day = due - timedelta(days=30), due - timedelta(days=14)
    assert open_day.weekday() == 5 and timeutil.is_rest_day(open_day), "the ticket opens on a Saturday"
    # the reminder: run the job on Friday evening after the cut-off -> the message waits for Sunday 08:00
    assert remind_day == date(2027, 4, 1)
    friday = date(2027, 4, 2)
    scheduler.run_scheduled("inspection_calendar_watch", go(friday, 15, 0))
    db.rollback()
    waiting = list(db.scalars(select(m.Outbox)))
    assert waiting and all(r.status.value == "queued" for r in waiting)
    assert {timeutil.to_local(r.not_before).strftime("%Y-%m-%d %H:%M") for r in waiting} == {"2027-04-04 08:00"}
    scheduler.run_scheduled("outbox_dispatch", go(date(2027, 4, 3), 12, 0))
    db.rollback()
    assert all(r.status.value == "queued" for r in db.scalars(select(m.Outbox))), "nothing leaves on Shabbat"
    scheduler.run_scheduled("outbox_dispatch", go(date(2027, 4, 4), 8, 1))
    db.rollback()
    assert all(r.status.value == "sent" for r in db.scalars(select(m.Outbox)))
    # the ticket opens on Saturday 17.4 (the job runs every morning) but the visit is set for a working day
    scheduler.run_scheduled("recurring_tasks_open", go(open_day, 7, 0))
    db.rollback()
    ticket = db.scalars(select(m.Ticket)).one()
    visit = timeutil.to_local(ticket.scheduled_for).date()
    assert visit > open_day and not timeutil.is_rest_day(visit) and visit == date(2027, 4, 18)
    order = db.scalars(select(m.Outbox).where(m.Outbox.to_phone == world["lift"].phone_e164).order_by(m.Outbox.id.desc())).first()
    assert order.status.value == "queued", "the work order itself also waits for Sunday"
    # Passover eve (21.4.2027) at 15:00: a new message still waits for the day after the holiday
    assert timeutil.is_rest_day(date(2027, 4, 22))
    assert timeutil.next_allowed_send_time(at(date(2027, 4, 21), 15, 0)) == at(date(2027, 4, 23), 8, 0)


def test_the_watch_is_idempotent_under_the_scheduler_and_isolated_per_building(db, world):
    a, b = world["a"], world["b"]
    go(date(2027, 1, 4))
    for building, done in ((a, date(2026, 12, 20)), (b, date(2026, 1, 10))):
        inspection = row(db, building, "fire_extinguishers")
        inspections.record_done(db, inspection, done_on=done, certificate_file_path=None, person_id=world["admin"].person_id)
        for other in inspections.ensure(db, building):
            if other.id != inspection.id:
                other.applicable = False
    db.commit()
    day = date(2027, 1, 12)
    assert scheduler.run_scheduled("inspection_calendar_watch", go(day)) is True
    assert scheduler.run_scheduled("inspection_calendar_watch", go(day, 9, 0)) is False, "one run per day"
    first = inspections.watch(db, at(day))                       # even called directly again, nothing repeats
    db.commit()
    assert first == {"reminders": 0, "certificate_requests": 0, "overdue": 0, "unknown": 0}
    committee_a = texts(db, phone(db, world["committee"]))
    assert committee_a == [], "building A is not due; building B's overdue inspection is not A's business"
    overdue = [r for r in db.scalars(select(m.Outbox)) if "עבר ולא הוזן" in (r.payload_json.get("params") or {}).get("text", "")]
    assert overdue and {r.building_id for r in overdue} == {b.id}
    assert [r["status"] for r in inspections.calendar_of(db, b) if r["key"] == "fire_extinguishers"] == ["overdue"]
    assert [r["status"] for r in inspections.calendar_of(db, a) if r["key"] == "fire_extinguishers"] == ["valid"]
    assert not any(tickets.open_tickets(db, a.id)), "B's recurring task opened nothing in A"


def test_changing_the_interval_or_marking_not_applicable_keeps_the_task_in_step(db, world):
    go(date(2027, 1, 4))
    inspection = row(db, world["a"], "gas_system")
    inspections.record_done(db, inspection, done_on=date(2024, 3, 31), certificate_file_path=None, person_id=world["admin"].person_id)
    assert inspection.next_due == date(2029, 3, 31)
    inspections.configure(db, inspection, applicable=True, interval_months=11, vendor_id=None, notes="x", person_id=world["admin"].person_id)
    task = db.get(m.RecurringTask, inspection.recurring_task_id)
    assert inspection.next_due == date(2025, 2, 28) and task.rrule == "FREQ=MONTHLY;INTERVAL=11" and task.next_due == date(2025, 2, 14)
    with pytest.raises(inspections.InspectionError):
        inspections.configure(db, inspection, applicable=True, interval_months=0, vendor_id=None, notes="", person_id=None)
    inspections.configure(db, inspection, applicable=False, interval_months=None, vendor_id=None, notes="", person_id=world["admin"].person_id)
    assert task.paused is True and status(db, world["a"], "gas_system") == "not_applicable"
