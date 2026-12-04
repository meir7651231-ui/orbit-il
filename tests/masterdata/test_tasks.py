"""Item 6: recurring maintenance tasks are added, edited, paused and resumed."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.core import models as m
from app.core import timeutil
from app.core.timeutil import local_today
from app.dispatch import recurring
from tests.conftest import fresh
from tests.masterdata.conftest import audit_rows, err, get, ok, post

TASK = {"title": "ניקיון חדר מדרגות", "trade": "cleaning", "freq": "WEEKLY", "interval": "1"}


def linked_vendor(db, building, name="מנקה", trade=m.Trade.CLEANING) -> m.Vendor:
    vendor = m.Vendor(name=name, trade=trade, phone_e164="+972528009001", active=True)
    db.add(vendor)
    db.flush()
    db.add(m.BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=trade, is_default=True))
    db.commit()
    return vendor


def task_named(db, title: str) -> m.RecurringTask:
    return db.scalar(select(m.RecurringTask).where(m.RecurringTask.title == title))


def test_committee_adds_a_task_and_it_opens_a_ticket_on_its_day(client, db, world):
    a = world["a"]
    vendor = linked_vendor(db, a)
    due = local_today() + timedelta(days=3)
    page = get(client, world["member"], f"/dashboard/{a.id}/setup/tasks")
    assert page.status_code == 200 and "משימה חדשה" in page.text and "מנקה" in page.text
    response = client.post(f"/dashboard/{a.id}/setup/tasks", headers={"Authorization": page.request.headers["authorization"], "Accept": "text/html"},
                           data={**TASK, "vendor_id": str(vendor.id), "next_due": due.isoformat(), "days": ["SU", "WE"]}, follow_redirects=False)
    assert "נוספה" in ok(response)
    fresh(db)
    task = task_named(db, "ניקיון חדר מדרגות")
    assert (task.rrule, task.next_due, task.vendor_id, task.trade, task.paused) == ("FREQ=WEEKLY;BYDAY=SU,WE", due, vendor.id, m.Trade.CLEANING, False)
    added = audit_rows(db, "recurring_task_added", entity_id=task.id)
    assert len(added) == 1 and added[0].actor == f"person:{world['member'].person_id}" and added[0].building_id == a.id
    listing = get(client, world["member"], f"/dashboard/{a.id}/setup/tasks").text
    assert "כל שבוע, בימים א&#39;, ד&#39;" in listing or "כל שבוע, בימים א', ד'" in listing
    # the day before nothing opens; on the day one ticket opens
    assert recurring.open_due(db, datetime.combine(due - timedelta(days=1), datetime.min.time()).replace(hour=7)) == []
    opened = recurring.open_due(db, datetime.combine(due, datetime.min.time()).replace(hour=7))
    assert len(opened) == 1 and opened[0].building_id == a.id and opened[0].description == "ניקיון חדר מדרגות"
    db.rollback()


def test_task_validation(client, db, world):
    a, b = world["a"], world["b"]
    foreign = linked_vendor(db, b, "ספק של בניין אחר")
    due = (local_today() + timedelta(days=1)).isoformat()
    cases = [({"title": ""}, "חובה למלא: שם המשימה"), ({"freq": "HOURLY"}, "יש לבחור תדירות"), ({"interval": "0"}, "בין 1 ל-99"),
             ({"interval": "x"}, "מספר שלם"), ({"next_due": ""}, "חובה למלא: המועד הבא"), ({"trade": "magic"}, "תחום"),
             ({"next_due": (local_today() - timedelta(days=1)).isoformat()}, "אינו יכול להיות בעבר"),
             ({"next_due": "2199-01-01"}, "רחוק מדי"), ({"vendor_id": str(foreign.id)}, "רק ספק שמשויך לבניין הזה")]
    for change, expected in cases:
        assert expected in err(post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks", {**TASK, "next_due": due, **change})), change
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.RecurringTask)) == 0
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks", {"title": "בדיקת מעלית", "freq": "MONTHLY", "interval": "6", "next_due": due}))
    fresh(db)
    task = task_named(db, "בדיקת מעלית")
    assert task.rrule == "FREQ=MONTHLY;INTERVAL=6" and task.trade is None and task.vendor_id is None
    assert "כל 6 חודשים" in get(client, world["chair"], f"/dashboard/{a.id}/setup/tasks").text


def test_pause_stops_tickets_and_resume_skips_the_missed_dates(client, db, world):
    a = world["a"]
    vendor = linked_vendor(db, a)
    start = local_today() + timedelta(days=1)
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks", {**TASK, "vendor_id": str(vendor.id), "next_due": start.isoformat()}))
    fresh(db)
    task = task_named(db, "ניקיון חדר מדרגות")
    base = f"/dashboard/{a.id}/setup/tasks/{task.id}"
    assert "הושהתה" in ok(post(client, world["member"], f"{base}/pause"))
    assert "כבר מושהית" in err(post(client, world["member"], f"{base}/pause"))
    fresh(db)
    assert db.get(m.RecurringTask, task.id).paused is True
    assert "מושהית" in get(client, world["member"], f"/dashboard/{a.id}/setup/tasks").text
    later = start + timedelta(days=23)                                         # three weekly dates pass while paused
    moment = datetime.combine(later, datetime.min.time()).replace(hour=7)
    assert recurring.open_due(db, moment) == []
    assert recurring.schedule(db, a.id) == [] and recurring.overview(db, a.id)["upcoming"] == []      # residents are not told a date
    db.rollback()
    with timeutil.frozen_time(moment):
        message = ok(post(client, world["member"], f"{base}/resume"))
        assert "חודשה" in message
        fresh(db)
        task = db.get(m.RecurringTask, task.id)
        assert task.paused is False and task.next_due == start + timedelta(days=28) and task.next_due >= local_today()
        assert recurring.open_due(db, moment) == []                              # the missed visits are not opened in a row
        assert "אינה מושהית" in err(post(client, world["member"], f"{base}/resume"))
    opened = recurring.open_due(db, datetime.combine(task.next_due, datetime.min.time()).replace(hour=7))
    assert len(opened) == 1
    db.rollback()
    assert [row.action for row in db.scalars(select(m.AuditLog).where(m.AuditLog.entity == "recurring_tasks").order_by(m.AuditLog.id))] \
        == ["recurring_task_added", "recurring_task_paused", "recurring_task_resumed"]
    resumed = audit_rows(db, "recurring_task_resumed", entity_id=task.id)[0]
    assert resumed.before_json == {"next_due": start.isoformat()} and resumed.after_json["next_due"] == task.next_due.isoformat()


def test_task_edit_and_isolation(client, db, world):
    a, b = world["a"], world["b"]
    due = (local_today() + timedelta(days=5)).isoformat()
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks", {**TASK, "next_due": due}))
    ok(post(client, world["committee_b"], f"/dashboard/{b.id}/setup/tasks", {**TASK, "title": "גינון של ב", "next_due": due}))
    fresh(db)
    task, task_b = task_named(db, "ניקיון חדר מדרגות"), task_named(db, "גינון של ב")
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks/{task.id}",
            {"title": "ניקיון לובי", "trade": "cleaning", "freq": "DAILY", "interval": "2", "next_due": due}))
    fresh(db)
    task = db.get(m.RecurringTask, task.id)
    assert (task.title, task.rrule) == ("ניקיון לובי", "FREQ=DAILY;INTERVAL=2")
    updated = audit_rows(db, "recurring_task_updated", entity_id=task.id)[0]
    assert updated.before_json == {"title": "ניקיון חדר מדרגות", "rrule": "FREQ=WEEKLY"} and updated.after_json == {"title": "ניקיון לובי", "rrule": "FREQ=DAILY;INTERVAL=2"}
    form = {**TASK, "title": "חטיפה", "next_due": due}
    # B's task through A's address: 404. A's committee on B's address: 403. An apartment owner: 403 everywhere.
    for tail in ("", "/pause", "/resume"):
        assert post(client, world["chair"], f"/dashboard/{a.id}/setup/tasks/{task_b.id}{tail}", form).status_code == 404
        assert post(client, world["chair"], f"/dashboard/{b.id}/setup/tasks/{task_b.id}{tail}", form).status_code == 403
        assert post(client, world["owner"], f"/dashboard/{a.id}/setup/tasks/{task.id}{tail}", form).status_code == 403
        assert client.post(f"/dashboard/{a.id}/setup/tasks/{task.id}{tail}", data=form).status_code == 401
    assert post(client, world["owner"], f"/dashboard/{a.id}/setup/tasks", form).status_code == 403
    assert post(client, world["chair"], f"/dashboard/{b.id}/setup/tasks", form).status_code == 403
    fresh(db)
    assert db.get(m.RecurringTask, task_b.id).title == "גינון של ב" and db.get(m.RecurringTask, task_b.id).paused is False
    assert db.scalar(select(func.count()).select_from(m.RecurringTask)) == 2
    assert "גינון של ב" not in get(client, world["chair"], f"/dashboard/{a.id}/setup/tasks").text
