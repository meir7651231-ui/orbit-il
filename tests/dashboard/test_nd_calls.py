"""The service-calls screens in the new design: the planner data the handler adds, and that both
pages still carry every form and every state (they are read by people, so the text is the test)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from app.core import models as m
from app.core.timeutil import local_today, to_local
from app.dashboard.routes_committee import visit_planner
from tests.conftest import fresh, make_building
from tests.dashboard.conftest import ADMIN_PHONE, CHAIR_PHONE, login

HTML = {"accept": "text/html"}


def row(ticket_id: int, at: datetime | None) -> dict:
    return {"ticket_id": ticket_id, "scheduled_for": at, "summary": f"תקלה {ticket_id}", "status": "scheduled",
            "urgency": "normal", "vendor_name": None}


def test_visit_planner_groups_real_visits_by_local_day_and_always_shows_today():
    today = date(2026, 12, 6)                                            # a Sunday
    noon = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    days = visit_planner([row(1, noon + timedelta(days=1, hours=2)), row(2, None), row(3, noon + timedelta(days=1)),
                          row(4, noon - timedelta(days=2))], today)
    assert [d["date"] for d in days] == [date(2026, 12, 4), today, date(2026, 12, 7)]
    assert [(d["is_today"], d["past"]) for d in days] == [(False, True), (True, False), (False, False)]
    assert days[1]["visits"] == [] and days[1]["weekday"] == "ראשון" and days[0]["weekday"] == "שישי"
    assert [v["ticket_id"] for v in days[2]["visits"]] == [3, 1], "sorted by time; the unscheduled ticket is left out"
    assert days[2]["visits"][0]["time"] == f"{to_local(noon + timedelta(days=1)):%H:%M}"
    assert [d["is_today"] for d in visit_planner([], today)] == [True]


def test_the_wall_shows_one_note_per_open_ticket_the_real_visits_and_the_new_ticket_form(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    page = client.get(f"{base}/tickets", headers=HTML).text
    assert 'class="nd-calls"' in page
    open_ids = [t.id for t in db.scalars(select(m.Ticket).where(m.Ticket.building_id == demo.id,
                                                                m.Ticket.status.notin_(["closed", "cancelled"])))]
    assert open_ids and page.count('class="cl-note ') == len(open_ids)
    for ticket_id in open_ids:
        assert f'href="{base}/tickets/{ticket_id}" data-cl-pick="cl-order-{ticket_id}"' in page
        assert f'id="cl-order-{ticket_id}"' in page
    scheduled = db.scalar(select(m.Ticket).where(m.Ticket.building_id == demo.id, m.Ticket.scheduled_for.is_not(None)))
    assert page.count('class="cl-visit ') == 1 and f"{to_local(scheduled.scheduled_for):%H:%M}" in page
    assert f"{local_today().day}.{local_today().month}.{local_today().year}" in page
    assert "אין ביקורים שנקבעו להיום." in page and "נסגרו לאחרונה" in page
    assert f'<form method="post" action="{base}/tickets">' in page and 'name="description" required' in page
    for field in ("category", "urgency", "location", "unit_id", "estimate"):
        assert f'name="{field}"' in page
    assert "style=" not in page and "<style" not in page and "onclick" not in page, "the CSP allows no inline style or handler"


def test_an_empty_wall_and_the_full_work_order_with_its_actions(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    order = client.get(f"{base}/tickets/5", headers=HTML).text
    assert 'data-nd-calls="order"' in order and "הזמנת עבודה" in order and "ציר הזמן" in order and "הצעות מחיר" in order
    assert order.count(f'action="{base}/tickets/5/approve"') == 3 and f'action="{base}/tickets/5/reject"' in order
    assert f'action="{base}/tickets/5/cancel"' in order and "style=" not in order
    closed = client.get(f"{base}/tickets/1", headers=HTML).text
    assert "/cancel" not in closed and "נסגרה" in closed

    fresh(db)
    other = make_building(db, "בניין ריק", units=0)
    db.commit()
    login(client, ADMIN_PHONE)
    empty = client.get(f"/dashboard/{other.id}/tickets", headers=HTML)
    assert empty.status_code == 200
    assert "אין קריאות פתוחות." in empty.text and "עוד לא נסגרו קריאות." in empty.text
    assert "אין ביקורים שנקבעו להיום." in empty.text and 'class="cl-visit ' not in empty.text


def test_the_work_order_keeps_verification_rejection_and_the_emergency_log(client, db, demo):
    from app.dispatch import emergency, tickets

    base = f"/dashboard/{demo.id}"
    waiting = db.get(m.Ticket, 3)                                         # scheduled in the seed
    for status in ("in_progress", "done_by_vendor"):
        assert tickets.move(db, waiting, status, actor=f"vendor:{waiting.assigned_vendor_id}")
    urgent = tickets.create(db, demo.id, category="plumbing", description="הצפה בחניון, המים עולים", location="חניון",
                            urgency="emergency", reporter_person_id=waiting.reporter_person_id, source="whatsapp")
    state = emergency.start(db, urgent, {"kind": "flood"})
    db.commit()
    login(client, CHAIR_PHONE)

    verify = client.get(f"{base}/tickets/3", headers=HTML).text
    assert f'<form method="post" action="{base}/tickets/3/verify">' in verify and "אישור שהתקלה טופלה" in verify
    assert f'action="{base}/tickets/3/cancel"' in verify and 'name="reason" type="text" required' in verify

    log = client.get(f"{base}/tickets/{urgent.id}", headers=HTML).text
    assert "שיגור החירום" in log and log.count('data-label="ערוץ"') == len(state["dispatches"]) > 0
    assert "חירום" in log and "style=" not in log
    wall = client.get(f"{base}/tickets", headers=HTML).text
    assert f'id="cl-order-{urgent.id}"' in wall and '<em class="cl-stamp red">חירום</em>' in wall

    token = client.get(f"{base}/tickets/5", headers=HTML).text.split('name="csrf_token" value="')[1].split('"')[0]
    done = client.post(f"{base}/tickets/5/reject", data={"note": "יקר מדי", "csrf_token": token}, headers=HTML)
    rejected = done.text if done.status_code == 200 else client.get(done.headers["location"], headers=HTML).text
    assert "הבקשה נדחתה" in rejected and "יקר מדי" in rejected, "the reason is on the ticket's log"
    fresh(db)
    assert db.get(m.Ticket, 5).status.value == "escalated"


def test_the_dark_theme_keeps_the_paper_readable():
    from pathlib import Path

    css = (Path(__file__).resolve().parents[2] / "app/static/nd/calls.css").read_text(encoding="utf-8")
    dark = [line for line in css.splitlines() if "--lampC" in line and ("prefers-color-scheme:dark" in line or 'data-theme="dark"' in line)]
    assert len(dark) == 2, "both the system setting and the shell's switch"
    for line in dark:
        lamp = line.split("--lampC:#")[1][:6]
        assert min(int(lamp[i:i + 2], 16) for i in (0, 2, 4)) >= 0xB8, "the lamp multiplies the paper: darker than this and small text fails contrast"
        assert "--paper-mut:" in line and "--ink-2:" in line
