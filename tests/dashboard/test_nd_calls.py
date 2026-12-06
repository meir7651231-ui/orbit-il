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
