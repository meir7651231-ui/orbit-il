"""The units screens in the new design: what the route handlers add to the template context
(app/dashboard/units_view.py) and that the pages keep every action, on the demo building."""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import func, select

from app.billing import debt, ledger, payments
from app.core import models as m
from app.core.auth import CurrentUser
from app.core.timeutil import local_today
from app.dashboard import units_view
from tests.conftest import auth_headers, fresh, make_building, make_phone, make_user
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


def test_intercom_shows_only_residents_who_really_wait_and_only_to_the_company_owner(db, demo):
    waiting = db.scalar(select(m.Conversation).where(m.Conversation.handoff_status == m.HandoffStatus.PENDING))
    assert waiting is not None and waiting.state_json["handoff"]["target"] == "owner"
    admin, member = user(m.UserRole.ADMIN), user(m.UserRole.COMMITTEE, demo.id)
    rows = units_view.waiting_messages(db, demo.id, admin)
    assert len(rows) == 1 and rows[0]["can_open"] and rows[0]["summary"] == waiting.state_json["handoff"]["summary"]
    unit = db.get(m.Unit, rows[0]["unit_id"])
    assert waiting.person_id in [link.person_id for link in unit.unit_persons] and unit.building_id == demo.id
    assert units_view.waiting_messages(db, demo.id, member) == []
    # also a request the resident was told goes to the committee stays in the owner's queue: what a
    # resident wrote to the assistant was never shown to committee members (it may be about one of them)
    waiting.state_json = {**waiting.state_json, "handoff": {**waiting.state_json["handoff"], "target": "committee"}}
    db.flush()
    assert units_view.waiting_messages(db, demo.id, member) == []
    assert units_view.waiting_messages(db, demo.id, user(m.UserRole.OWNER_VIEWER)) == []
    assert len(units_view.waiting_messages(db, demo.id, admin)) == 1
    assert units_view.waiting_messages(db, demo.id + 999, admin) == [], "never another building's"
    waiting.handoff_status = m.HandoffStatus.TAKEN            # a person took it: it no longer rings
    db.flush()
    assert units_view.waiting_messages(db, demo.id, admin) == []
    db.rollback()


def odd_building(db):
    """A building with a basement, a ground floor numbered 0, a unit with no floor, a unit out of use,
    letters in unit numbers, and one unit in each money state (amounts with agorot)."""
    today = local_today()
    building = make_building(db, "מוזר", units=0)
    units = {}
    for number, floor, name in (("מ1", -1, "מרתף"), ("0א", 0, "קרקע"), ("7", 2, '<script>alert(1)</script>"x'), ("7א", 2, "שכן"),
                                ("חנות", None, None), ("12", 3, "זכות"), ("13", 3, "חלקי"), ("14", 3, "בלי חיוב"), ("99", 3, "כבויה")):
        unit = m.Unit(building_id=building.id, number=number, floor=floor, active=number != "99",
                      monthly_fee_agorot=0 if number == "14" else 35_050)
        db.add(unit)
        db.flush()
        units[number] = unit
        if name:
            person = m.Person(full_name=name, phone_e164=make_phone())
            db.add(person)
            db.flush()
            db.add(m.UnitPerson(unit_id=unit.id, person_id=person.id, role=m.UnitRole.TENANT if number == "7א" else m.UnitRole.OWNER,
                                is_payer=True))
    late, coming = date(today.year, 1, 10), date(today.year + 1, 1, 10)       # one charge overdue, one not due yet
    for unit in units.values():
        if unit.active and unit.monthly_fee_agorot:
            db.add_all([m.Charge(building_id=building.id, unit_id=unit.id, period=f"{today.year}-01", amount_agorot=35_050, due_date=late),
                        m.Charge(building_id=building.id, unit_id=unit.id, period=f"{today.year}-12", amount_agorot=35_050, due_date=coming)])
    db.flush()
    for number, amount in (("12", 100_001), ("13", 10_001), ("0א", 35_050)):
        payments.record_payment(db, building_id=building.id, unit_id=units[number].id, amount_agorot=amount, method="cheque",
                                source="manual", send_receipt=False)
    tenant = db.scalar(select(m.Person).where(m.Person.full_name == "חלקי"))
    db.add(m.Conversation(building_id=building.id, person_id=tenant.id, phone_e164=tenant.phone_e164,
                          handoff_status=m.HandoffStatus.PENDING,
                          state_json={"handoff": {"target": "committee", "topic": "complaint_neighbor", "opened_at": "2026-12-01T10:00:00+00:00",
                                                  "summary": "<img src=x> השכן מהוועד מרעיש"}}))
    db.flush()
    return building, units


def test_amounts_states_and_odd_floors_are_computed_from_the_records(client, db):
    building, units = odd_building(db)
    admin, member = make_user(db, "admin", None, "מנהל"), make_user(db, "committee", building, "חברת ועד")
    stranger = make_user(db, "committee", make_building(db, "אחר", units=1), "ועד אחר")
    viewer = make_user(db, "owner_viewer", building, "בעל דירה")
    db.commit()
    today = local_today()
    expected = {"מ1": (70_100, 35_050, "debt"), "0א": (35_050, 0, "due"), "13": (60_099, 25_049, "debt"),
                "12": (-29_901, 0, "ok"), "14": (0, 0, "ok"), "חנות": (70_100, 35_050, "debt")}
    for number, (balance, overdue, state) in expected.items():
        unit = units[number]
        got = (ledger.unit_statement(db, unit.id).balance_agorot, debt.overdue_total(db, unit.id, today))
        assert got == (balance, overdue) and units_view.state_of(*got) == state, number
    strip = {c["month"]: c for c in units_view.year_strip(db, units["13"].id, today)}
    assert (strip[1]["state"], strip[1]["paid"], strip[12]["state"]) == ("part", 10_001, "wait")
    assert {c["state"] for month, c in strip.items() if month not in (1, 12)} == {"none"}
    assert [c["state"] for c in units_view.year_strip(db, units["12"].id, today) if c["charged"]] == ["paid", "paid"], "credit covers both"
    assert {c["state"] for c in units_view.year_strip(db, units["14"].id, today)} == {"none"}

    base = f"/dashboard/{building.id}"
    as_admin, as_member = {**HTML, **auth_headers(admin)}, {**HTML, **auth_headers(member)}
    page = client.get(f"{base}/units", headers=as_member).text
    counts = dict(re.findall(r'<div class="u-(ok|due|debt)"><b class="num">(\d+)', page))
    assert counts == {"ok": "2", "due": "1", "debt": "5"}, "the unit out of use is on the wall but not on the counters"
    assert re.findall(r'role="group" aria-label="(קומה [^"]*|דירות ש[^"]*)"', page) == [
        "קומה 3", "קומה 2", "קומה 0", "קומה -1", "דירות שהקומה שלהן לא רשומה"]
    assert page.count('class="u-slot u-off"') == 1 and "(לא בשימוש)" in page and "299.01" in page and "600.99" in page and "250.49" in page
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)" in page
    # privacy: what a resident wrote to the assistant reaches the company owner only, and is escaped
    assert "data-icom" not in page and "u-bell" not in page and "מרעיש" not in page
    page = client.get(f"{base}/units", headers=as_admin).text
    assert "data-icom" in page and "מרעיש" in page and "<img src=x" not in page and "&lt;img src=x" in page
    for number, unit in units.items():
        for headers in (as_admin, as_member):
            response = client.get(f"{base}/units/{unit.id}", headers=headers)
            assert response.status_code == 200, number
            text = response.text
            assert "<script>alert" not in text and "<img src=x" not in text and not INLINE.search(text.split("<main", 1)[1])
            assert ("מרעיש" in text) == (number == "13" and headers is as_admin), number
            assert "חתך הבניין: <span class=\"num\">4</span> קומות" in text, "the group with no floor is not a floor"
    text = client.get(f"{base}/units/{units['12'].id}", headers=as_member).text
    assert "data-count" not in text, "the balance is written in full, nothing counts up to it"
    assert '<b class="num">299.01 ₪</b>' in text and '<strong class="u-stamp">זכות</strong>' in text and "אין חוב בפיגור" in text
    text = client.get(f"{base}/units/{units['0א'].id}", headers=as_member).text
    assert '<strong class="u-stamp">חוב, טרם בפיגור</strong>' in text and "למטה, לקומה -1, דירה מ1" in text and "למעלה, לקומה 2" in text
    text = client.get(f"{base}/units/{units['חנות'].id}", headers=as_member).text
    assert 'class="u-lift"' not in text and "הקומה לא רשומה" in text
    # who may open the pages did not change: the admin and this building's committee, nobody else
    other_unit = db.scalar(select(m.Unit).where(m.Unit.building_id != building.id))
    for who in (stranger, viewer):
        for path in (f"{base}/units", f"{base}/units/{units['7'].id}"):
            assert client.get(path, headers={**HTML, **auth_headers(who)}).status_code == 403
    assert client.get(f"{base}/units/{other_unit.id}", headers=as_member).status_code == 404
    # one view of a unit page = one record of the statement and one of the balances it shows
    fresh(db)
    before = db.scalar(select(func.max(m.AuditLog.id)))
    client.get(f"{base}/units/{units['7'].id}", headers=as_member)
    fresh(db)
    new = list(db.scalars(select(m.AuditLog).where(m.AuditLog.id > before)))
    assert sorted((row.action, row.entity, row.entity_id) for row in new) == [
        ("unit_balances_viewed", "buildings", building.id), ("unit_statement_viewed", "units", units["7"].id)]
    assert {row.actor for row in new} == {f"person:{member.person_id}"}


def test_a_big_building_and_a_building_of_one_unit(client, db):
    big, one = make_building(db, "גדול", units=0), make_building(db, "יחיד", units=1)
    for number in range(1, 131):
        db.add(m.Unit(building_id=big.id, number=str(number), floor=(number - 1) // 10, monthly_fee_agorot=30_000))
    admin = make_user(db, "admin", None, "מנהל")
    db.commit()
    headers = {**HTML, **auth_headers(admin)}
    page = client.get(f"/dashboard/{big.id}/units", headers=headers).text
    assert page.count('class="u-slot u-ok"') == 130 and "u-cols-8 u-wide" in page
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == big.id, m.Unit.number == "55"))
    page = client.get(f"/dashboard/{big.id}/units/{unit.id}", headers=headers).text
    assert page.count('class="u-frame ') == 10 and page.count('<li class="u-sfl') == 13 and page.count('<a class="u-cell ') == 130
    only = db.scalar(select(m.Unit).where(m.Unit.building_id == one.id))
    page = client.get(f"/dashboard/{one.id}/units/{only.id}", headers=headers).text
    assert 'class="u-lift"' not in page and "חתך הבניין: קומה אחת" in page and ": דירה אחת</h3>" in page
    assert "u-cols-1" in client.get(f"/dashboard/{one.id}/units", headers=headers).text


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
    assert "data-icom" not in page, "what a resident wrote to the assistant is for the company owner's queue only"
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


# ---- money typed in a form -------------------------------------------------------------------
BAD_AMOUNTS = ["1e3", "1E3", "1e+3", "1_000", "٣", "۳۵۰", "３５０", "NaN", "nan", "Infinity", "-Infinity", "inf", "-5", "(5)", "5-",
               "0", "0.00", "0.004", "", " ", "abc", "12.3.4", "0x10", "1 000 000 000 000", "99999999999"]
GOOD_AMOUNTS = {"350": 35_000, "350.5": 35_050, "350.50": 35_050, " 1,234.50 ": 123_450, "₪ 700": 70_000, "+12": 1_200,
                ".5": 50, "7.": 700}


def refused(parse, value, error) -> bool:
    try:
        parse(value)
    except error:
        return True
    return False


def test_the_money_parser_takes_plain_digits_only():
    from app.billing import common
    from app.billing.common import BillingError

    for text in ("1e3", "1E3", "1e-3", "1_000", "٣", "۳", "３", "NaN", "sNaN", "Infinity", "-Infinity", "inf", "", "--5", "1.2.3", "0x1f"):
        assert refused(common.to_agorot, text, BillingError), f"{text!r} was taken as an amount"
    for value in (float("nan"), float("inf"), True, None):
        assert refused(common.to_agorot, value, BillingError), f"{value!r} was taken as an amount"
    # what the other callers rely on (bank statements, the setup screens) still reads
    assert common.to_agorot("₪ 1,234.5") == 123_450 and common.to_agorot("120.00-") == -12_000
    assert common.to_agorot("(120.00)") == -12_000 and common.to_agorot("-35") == -3_500 and common.to_agorot(350) == 35_000
    assert common.to_agorot(350.1) == 35_010 and common.to_agorot(repr(350.1)) == 35_010 and common.to_agorot("0.005") == 1
    assert common.to_agorot(1e-05) == 0 and common.to_agorot(-2.5e-15) == 0, "a float cell never fails on its exponent form"
    assert common.to_agorot(1e16) == 10 ** 18


def test_a_bank_statement_cell_that_is_a_float_still_reads():
    from app.billing import bank_import

    assert bank_import._money(350.1) == 35_010 and bank_import._money(1e-05) == 0 and bank_import._money("1,234.50") == 123_450


def test_parse_amount_of_the_committee_forms():
    from fastapi import HTTPException

    from app.dashboard.routes_committee import parse_amount

    for text in BAD_AMOUNTS:
        assert refused(parse_amount, text, HTTPException), f"{text!r} was taken as an amount"
    for text, agorot in GOOD_AMOUNTS.items():
        assert parse_amount(text) == agorot, text


def test_record_payment_refuses_amounts_that_are_not_plain_positive_numbers(client, db, demo):
    login(client, CHAIR_PHONE)
    base = f"/dashboard/{demo.id}"
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    path = f"{base}/units/{unit.id}"

    def count() -> int:
        fresh(db)
        return db.scalar(select(func.count()).select_from(m.Payment).where(m.Payment.unit_id == unit.id))

    before, balance = count(), payments.unit_balance(db, unit.id)
    for text in BAD_AMOUNTS:
        for back, target in (("unit", path), ("", f"{base}/billing")):
            answer = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": text, "method": "cheque", "back": back},
                          token_from=path)
            if back == "unit":                          # the unit page: back to it with the reason
                assert answer.status_code == 303 and answer.headers["location"].startswith(target), (text, answer.status_code)
                assert flash_of(client, answer).startswith("bad"), text
            else:                                       # the billing screen: its pad comes back open, with the reason
                assert answer.status_code == 422 and 'role="alert"' in answer.text, (text, answer.status_code)
    assert count() == before and payments.unit_balance(db, unit.id) == balance == 70_000, "nothing was recorded"
    good = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": "100.50", "method": "cheque", "back": "unit"},
                token_from=path)
    assert flash_of(client, good).startswith("good")
    assert count() == before + 1 and payments.unit_balance(db, unit.id) == 70_000 - 10_050


# ---- the lamps, against the records ----------------------------------------------------------
def test_lamp_colours_red_is_overdue_amber_owes_not_due_green_balanced(client, db):
    building, units = odd_building(db)
    today = local_today()
    chair = make_user(db, "committee", building)
    db.commit()
    page = client.get(f"/dashboard/{building.id}/units", headers={**auth_headers(chair), **HTML}).text
    lamps = dict(re.findall(r'data-unit="(\d+)"[^>]*>\s*<span class="u-box u-(\w+)"', page))
    assert len(lamps) == len(units)
    for unit in units.values():
        balance, overdue = payments.unit_balance(db, unit.id), debt.overdue_total(db, unit.id, today)
        expected = "off" if not unit.active else "debt" if overdue > 0 else "due" if balance > 0 else "ok"
        assert lamps[str(unit.id)] == expected, unit.number
    assert [lamps[str(units[n].id)] for n in ("7", "0א", "12")] == ["debt", "due", "ok"], "all three lamps are on this wall"
    # the colour each lamp class is given: green, amber, red
    with open("app/static/nd/units.css", encoding="utf-8") as handle:
        css = handle.read()
    for name, colour in (("--ok", "#27c26c"), ("--part", "#f2a01e"), ("--debt", "#e8283f")):
        assert f"{name}:{colour}" in css
    for cls, var in (("u-ok", "--ok"), ("u-due", "--part"), ("u-debt", "--debt")):
        assert re.search(rf"\.nd-units \.{cls}\{{--c:var\({var}\)", css), cls
    assert re.search(r"\.u-box \.u-led\{[^}]*var\(--c\)", css)


# ---- the year strip and the overdue debt agree, interest charges included ---------------------
def interest_unit(db, basis: str | None):
    today = local_today()
    building = make_building(db, "ריבית", units=1, late_interest_basis=basis)
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id))
    past = date(today.year, 1, 10)
    db.add_all([m.Charge(building_id=building.id, unit_id=unit.id, period=f"{today.year}-01", amount_agorot=35_000, due_date=past),
                m.Charge(building_id=building.id, unit_id=unit.id, period=f"{today.year}-01", amount_agorot=1_250, due_date=past,
                         type=m.ChargeType.INTEREST)])
    db.flush()
    return building, unit, today


def test_year_strip_and_overdue_total_agree_on_interest_charges(db):
    # no recorded basis for interest: the interest charge is in the ledger but is not overdue debt
    building, unit, today = interest_unit(db, None)
    strip = units_view.year_strip(db, unit.id, today)
    assert debt.overdue_total(db, unit.id, today) == 35_000 == sum(c["overdue"] for c in strip)
    assert strip[0]["charged"] == 36_250 and strip[0]["state"] == "debt"
    assert sum(c["charged"] - c["paid"] for c in strip) == ledger.unit_statement(db, unit.id).balance_agorot == 36_250
    payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=35_000, method="cheque", source="manual",
                            send_receipt=False)
    strip = units_view.year_strip(db, unit.id, today)
    balance, overdue = payments.unit_balance(db, unit.id), debt.overdue_total(db, unit.id, today)
    assert (balance, overdue) == (1_250, 0) and units_view.state_of(balance, overdue) == "due"
    assert sum(c["overdue"] for c in strip) == 0 and not [c for c in strip if c["state"] in ("debt", "part")], \
        "no red month while the unit has no overdue debt"
    assert strip[0]["state"] == "open" and strip[0]["charged"] - strip[0]["paid"] == 1_250

    # with a recorded basis the interest charge is overdue debt like any other charge
    building, unit, today = interest_unit(db, "סעיף 12 בתקנון")
    strip = units_view.year_strip(db, unit.id, today)
    assert debt.overdue_total(db, unit.id, today) == 36_250 == sum(c["overdue"] for c in strip)
    payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=35_000, method="cheque", source="manual",
                            send_receipt=False)
    strip = units_view.year_strip(db, unit.id, today)
    assert debt.overdue_total(db, unit.id, today) == 1_250 == sum(c["overdue"] for c in strip)
    assert strip[0]["state"] == "part" and units_view.state_of(payments.unit_balance(db, unit.id), 1_250) == "debt"


def test_year_strip_red_months_add_up_to_the_overdue_debt_of_the_year(db, demo):
    today = local_today()
    for unit in db.scalars(select(m.Unit).where(m.Unit.building_id == demo.id)):
        strip = units_view.year_strip(db, unit.id, today)
        this_year = sum(i.balance_agorot for i in debt.overdue_items(db, unit.id, today)
                        if (i.charge.period or "").startswith(f"{today.year}-"))
        assert sum(c["overdue"] for c in strip) == this_year
        assert all((c["state"] in ("debt", "part")) == (c["overdue"] > 0) for c in strip)


# ---- the scene inside the frame --------------------------------------------------------------
def test_the_scene_obeys_the_frame_and_nothing_is_fixed_over_it(client, db, demo):
    with open("app/static/nd/units.css", encoding="utf-8") as handle:
        css = handle.read()
    root = re.search(r"\n\.nd-units\{position:relative;[^}]*\}", css).group(0)
    for part in ("margin:0", "max-width:none", "border:0", "border-radius:0", "box-shadow:none", "var(--nd-top", "var(--nd-gutter",
                 "var(--nd-foot", "background:"):
        assert part in root, part
    assert "position:fixed" not in css and "position:sticky" not in css, "nothing floats over the mailboxes, the panel or the phone bar"
    assert "@media print" in css
    for size in re.findall(r"font-size:([\d.]+)(rem|px)", css):
        assert float(size[0]) * (16 if size[1] == "rem" else 1) >= 12, size
    for block in re.findall(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{([^{]*)\{", css):
        assert ':root:not([data-theme="light"])' in block, "the theme switch wins over the system scheme"
    with open("app/static/nd/units.js", encoding="utf-8") as handle:
        script = handle.read()
    assert "data-count" not in script and "countUp" not in script and "u-away" not in script and "u-away" not in css

    # the intercom has its own place in the lobby, above the wall of mailboxes
    tenant = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                       .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == demo.id))
    if not db.scalar(select(m.Conversation).where(m.Conversation.building_id == demo.id,
                                                  m.Conversation.handoff_status == m.HandoffStatus.PENDING)):
        db.add(m.Conversation(building_id=demo.id, person_id=tenant.id, phone_e164=tenant.phone_e164,
                              handoff_status=m.HandoffStatus.PENDING,
                              state_json={"handoff": {"topic": "other", "opened_at": "2026-12-01T10:00:00+00:00", "summary": "שלום"}}))
        db.commit()
    login(client, ADMIN_PHONE)
    page = client.get(f"/dashboard/{demo.id}/units", headers=HTML).text
    assert page.count('class="u-icom"') == 1
    lobby = page.index('<section class="u-lobby"')
    assert lobby < page.index('class="u-icom"') < page.index('class="u-wallbox"') < page.index('class="u-ledger u-reg"')

    # on the unit page the ledger comes before the corridor, and the balance is written in full
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    page = client.get(f"/dashboard/{demo.id}/units/{unit.id}", headers=HTML).text
    assert page.index('class="u-ledgerbox"') < page.index('class="u-level"') < page.index('class="u-desk"')
    assert '<b class="num">700.00 ₪</b>' in page and "data-count" not in page


def test_building_lamps_agree_with_the_billing_package_unit_by_unit_and_stay_cheap(db, demo):
    """The unit page draws every unit of the building: its figures are read in a few statements,
    and each is what the one-unit functions of the billing package give."""
    from sqlalchemy import event

    from app.core.db import get_engine
    from app.dashboard.routes_committee import unit_people_rows

    today = local_today()
    demo.late_interest_basis = None
    unit7 = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id, m.Unit.number == "7"))
    db.add(m.Charge(building_id=demo.id, unit_id=unit7.id, period="2026-01", type=m.ChargeType.INTEREST,
                    amount_agorot=1_234, due_date=date(2026, 1, 10), description="ריבית"))
    db.commit()
    seen: list[str] = []

    def note(conn, cursor, statement, *rest):
        seen.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", note)
    try:
        lamps = units_view.building_lamps(db, demo.id, today)
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert len(seen) <= 8, len(seen)
    units = list(db.scalars(select(m.Unit).where(m.Unit.building_id == demo.id)))
    assert set(lamps) == {u.id for u in units} and len(units) == 24
    assert any(figures["overdue"] > 0 for figures in lamps.values())
    for unit in units:
        figures = lamps[unit.id]
        assert figures["balance"] == payments.unit_balance(db, unit.id), unit.number
        assert figures["overdue"] == debt.overdue_total(db, unit.id, today), unit.number
        assert figures["people"] == unit_people_rows(db, unit.id), unit.number
    # with a recorded basis for interest the interest charge becomes overdue debt in both
    demo.late_interest_basis = "החלטת אסיפה"
    db.commit()
    assert units_view.building_lamps(db, demo.id, today)[unit7.id]["overdue"] == debt.overdue_total(db, unit7.id, today)
    # another building's records never enter
    other = make_building(db)
    db.commit()
    assert units_view.building_lamps(db, other.id, today).keys().isdisjoint(lamps)
