"""The units screens in the new design: what the route handlers add to the template context
(app/dashboard/units_view.py) and that the pages keep every action, on the demo building."""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import select

from app.billing import ledger
from app.core import models as m
from app.core.auth import CurrentUser
from app.dashboard import units_view
from tests.conftest import fresh
from tests.dashboard.conftest import ADMIN_PHONE, CHAIR_PHONE, HTML, flash_of, login, post

INLINE = re.compile(r"<style|<script(?![^>]*\bsrc=)|\sstyle=|\son[a-z]+=", re.I)


def user(role: m.UserRole, building_id: int | None = None) -> CurrentUser:
    return CurrentUser(user_id=1, person_id=1, role=role, full_name="בדיקה",
                       committee_building_ids={building_id} if building_id else set())


def rows_of(db, building) -> list[dict]:
    return [{"unit": unit, "balance": balance, "overdue": max(balance, 0), "owners": [], "tenants": []}
            for unit, balance in ledger.unit_balances(db, building.id)]


def test_state_and_name_on_the_mailbox():
    assert [units_view.state_of(0, 0), units_view.state_of(-500, 0), units_view.state_of(35000, 0),
            units_view.state_of(35000, 100)] == ["ok", "ok", "due", "debt"]
    people = [{"name": "שוכרת", "role": "tenant", "is_payer": False}, {"name": "בעלים", "role": "owner", "is_payer": False}]
    assert units_view.primary_name(people) == "בעלים"
    people[0]["is_payer"] = True
    assert units_view.primary_name(people) == "שוכרת" and units_view.primary_name([]) == ""


def test_plate_takes_the_number_from_the_address_on_record():
    assert units_view.plate("הדקל 12") == {"street": "הדקל", "number": "12"}
    assert units_view.plate("שדרות הנשיא 104א") == {"street": "שדרות הנשיא", "number": "104א"}
    assert units_view.plate("שדרות הנשיא") == {"street": "שדרות הנשיא", "number": ""}
    assert units_view.plate(None) == {"street": "", "number": ""}


def test_lobby_groups_the_real_units_by_their_real_floor(db, demo):
    lobby = units_view.lobby(rows_of(db, demo))
    assert [f["floor"] for f in lobby["floors"]] == [6, 5, 4, 3, 2, 1]
    assert [[r["unit"].number for r in f["units"]] for f in lobby["floors"]][-1] == ["1", "2", "3", "4"]
    assert lobby["columns"] == 4 and all(f["blanks"] == 0 and f["blanks_narrow"] == 0 for f in lobby["floors"])
    assert sum(lobby["counts"].values()) == 24 and lobby["counts"]["debt"] == 3


def test_lobby_handles_any_building_size_and_units_without_a_floor(db, demo):
    for number in range(100, 111):                       # 11 more units on floor 6, 2 with no floor on record
        db.add(m.Unit(building_id=demo.id, number=str(number), floor=6))
    db.add_all([m.Unit(building_id=demo.id, number="מחסן", floor=None), m.Unit(building_id=demo.id, number="חנות", floor=None)])
    db.flush()
    lobby = units_view.lobby(rows_of(db, demo))
    assert lobby["columns"] == units_view.WALL_COLUMNS_MAX == 8
    top, last = lobby["floors"][0], lobby["floors"][-1]
    assert top["floor"] == 6 and len(top["units"]) == 15 and top["blanks"] == 1 and top["blanks_narrow"] == 1
    assert last["floor"] is None and {r["unit"].number for r in last["units"]} == {"מחסן", "חנות"} and last["blanks"] == 6
    assert [r["unit"].number for r in top["units"]][:5] == ["21", "22", "23", "24", "100"], "by number, not by text"
    db.rollback()


def test_floor_view_is_the_real_floor_and_its_real_neighbours(db, demo):
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    view = units_view.floor_view(db, demo.id, unit, date(2026, 12, 6), lambda unit_id: [])
    assert view["here"]["floor"] == 2 and [r["unit"].number for r in view["here"]["units"]] == ["5", "6", "7", "8"]
    assert [r["current"] for r in view["here"]["units"]] == [False, False, True, False]
    assert view["above"]["floor"] == 3 and view["below"]["floor"] == 1 and view["total"] == 24
    top = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "24"))
    view = units_view.floor_view(db, demo.id, top, date(2026, 12, 6), lambda unit_id: [])
    assert view["above"] is None and view["below"]["floor"] == 5


def test_year_strip_comes_from_the_charges_and_what_was_paid_on_them(db, demo):
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    charges = list(db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id, m.Charge.status != m.ChargeStatus.CANCELLED)))
    year = max(int(c.period[:4]) for c in charges)
    strip = units_view.year_strip(db, unit.id, date(year, 12, 31))
    assert len(strip) == 12 and [c["label"] for c in strip][:2] == ["ינו", "פבר"]
    charged = {int(c.period[5:7]): 0 for c in charges if c.period.startswith(str(year))}
    for c in charges:
        if c.period.startswith(str(year)):
            charged[int(c.period[5:7])] += c.amount_agorot
    for cell in strip:
        assert cell["charged"] == charged.get(cell["month"], 0)
        assert cell["state"] == "none" if not cell["charged"] else cell["state"] in ("paid", "part", "debt")
    assert sum(c["charged"] - c["paid"] for c in strip) == ledger.unit_statement(db, unit.id).balance_agorot == 70000
    assert {c["state"] for c in strip} >= {"paid", "debt", "none"}
    early = units_view.year_strip(db, unit.id, date(year, 1, 1))
    assert not [c for c in early if c["state"] in ("debt", "part")], "a charge is not late before its due date"


def test_intercom_shows_only_residents_who_really_wait_and_only_to_who_answers(db, demo):
    waiting = db.scalar(select(m.Conversation).where(m.Conversation.handoff_status == m.HandoffStatus.PENDING))
    assert waiting is not None and waiting.state_json["handoff"]["target"] == "owner"
    admin, member = user(m.UserRole.ADMIN), user(m.UserRole.COMMITTEE, demo.id)
    rows = units_view.waiting_messages(db, demo.id, admin)
    assert len(rows) == 1 and rows[0]["can_open"] and rows[0]["summary"] == waiting.state_json["handoff"]["summary"]
    unit = db.get(m.Unit, rows[0]["unit_id"])
    assert waiting.person_id in [link.person_id for link in unit.unit_persons] and unit.building_id == demo.id
    assert units_view.waiting_messages(db, demo.id, member) == [], "this one was promised an answer from the company"
    waiting.state_json = {**waiting.state_json, "handoff": {**waiting.state_json["handoff"], "target": "committee"}}
    db.flush()
    for_member = units_view.waiting_messages(db, demo.id, member)
    assert len(for_member) == 1 and not for_member[0]["can_open"]
    assert units_view.waiting_messages(db, demo.id + 999, admin) == []
    waiting.handoff_status = m.HandoffStatus.TAKEN            # a person took it: it no longer rings
    db.flush()
    assert units_view.waiting_messages(db, demo.id, admin) == []
    db.rollback()


def test_units_list_page_keeps_everything_and_obeys_the_csp(client, db, demo):
    login(client, CHAIR_PHONE)
    base = f"/dashboard/{demo.id}"
    page = client.get(f"{base}/units", headers=HTML).text
    assert 'class="nd-units"' in page and not INLINE.search(page.split("<main", 1)[1])
    units = list(db.scalars(select(m.Unit).where(m.Unit.building_id == demo.id)))
    for unit in units:
        assert page.count(f'href="{base}/units/{unit.id}"') == 2, "a mailbox and a line in the register"
    assert page.count('class="u-slot u-') == 24 and page.count('class="u-slot u-debt"') == 3
    assert f'href="{base}/setup/units"' in page and "חסוי" in page and "מזה בפיגור" in page and "(משלם)" in page
    assert "data-icom" not in page, "the chair is not shown a message the company answers"
    login(client, ADMIN_PHONE)
    page = client.get(f"{base}/units", headers=HTML).text
    assert "data-icom" in page and page.count('class="u-bell"') == 1 and "יש הודעה מהדייר" in page
    conversation = db.scalar(select(m.Conversation).where(m.Conversation.handoff_status == m.HandoffStatus.PENDING))
    assert f'href="/admin/handoff/{conversation.id}"' in page


def test_unit_page_keeps_every_action_and_obeys_the_csp(client, db, demo):
    login(client, CHAIR_PHONE)
    base = f"/dashboard/{demo.id}"
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    path = f"{base}/units/{unit.id}"
    page = client.get(path, headers=HTML).text
    assert 'data-nd-units="unit"' in page and not INLINE.search(page.split("<main", 1)[1])
    for href in (f"{base}/units", f"{base}/setup/units/{unit.id}", f"{path}/statement.pdf", f"{path}/statement.csv"):
        assert f'href="{href}"' in page, href
    assert f'action="{base}/billing/payments"' in page and 'name="csrf_token"' in page
    assert f'name="unit_id" value="{unit.id}"' in page and 'name="back" value="unit"' in page
    for field in ('name="amount"', 'name="method"', 'name="received_on"', 'value="cash_reported"'):
        assert field in page, field
    assert "700.00" in page and "חוב בפיגור" in page and "מזה בפיגור" in page and "מי בדירה" in page
    neighbours = list(db.scalars(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.floor == unit.floor)))
    assert page.count('class="u-frame ') == len(neighbours) == 4 and page.count("u-sel u-open") == 1
    for other in db.scalars(select(m.Unit).where(m.Unit.building_id == demo.id)):
        assert f'href="{base}/units/{other.id}"' in page, "every real unit is on the building section"
    assert page.count('<li class="u-sfl') == 6
    assert client.get(f"{path}/statement.pdf").content[:5] == b"%PDF-"
    paid = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": "700", "method": "cheque", "back": "unit"},
                token_from=path)
    assert paid.headers["location"].startswith(path) and flash_of(client, paid).startswith("good")
    fresh(db)
    page = client.get(path, headers=HTML).text
    assert "מאוזן" in page and "אין חוב בפיגור" in page and "/receipts/" in page and "הורדה" in page
    viewed = list(db.scalars(select(m.AuditLog.action).where(m.AuditLog.building_id == demo.id,
                                                             m.AuditLog.action.in_(["unit_statement_viewed", "unit_balances_viewed"]))))
    assert "unit_statement_viewed" in viewed and "unit_balances_viewed" in viewed
