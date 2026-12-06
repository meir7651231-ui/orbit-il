"""The bank screen in the new design: what the handler adds to the page (the lines of the last
three months with the computed balance after each, the sums, who the money was paid to) comes from
the bank lines the building holds and from nothing else, and the page keeps every form it had."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core import models as m
from app.core import timeutil
from app.dashboard import routes_committee
from tests.billing.conftest import local, make_billing_building, make_vendors
from tests.conftest import fresh
from tests.dashboard.conftest import HTML, login


@pytest.fixture
def house(db):
    timeutil.set_clock(lambda: local(2026, 12, 20, 11))
    building = make_billing_building(db, units=4, start=date(2026, 9, 1), opening_bank_balance_agorot=1_000_000)
    chair = db.scalar(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id).order_by(m.CommitteeMember.id))
    user = m.User(person_id=chair.person_id, role="committee")
    db.add(user)
    db.commit()
    return {"building": building, "user": user, "base": f"/dashboard/{building.id}"}


def add_line(db, building, day: date, amount: int, description: str | None, *, status="auto", expense=None, balance=None):
    line = m.BankTransaction(building_id=building.id, value_date=day, amount_agorot=amount, description=description,
                             match_status=status, matched_expense_id=expense.id if expense else None,
                             balance_after_agorot=balance)
    db.add(line)
    db.flush()
    return line


def lines_of_three_months(db, building):
    """An old line outside the window, then October to December: two credits, a debit paid to a
    vendor through a matched expense, a debit matched to an expense without a vendor, and a debit
    nobody identified."""
    vendor = make_vendors(db)["cleaning"]
    cleaning = m.Expense(building_id=building.id, vendor_id=vendor.id, category="cleaning", amount_agorot=180_000, status="paid")
    power = m.Expense(building_id=building.id, vendor_id=None, category="electric", amount_agorot=39_000, status="paid")
    db.add_all([cleaning, power])
    db.flush()
    add_line(db, building, date(2026, 8, 30), -50_000, "ישן, מחוץ לתקופה")
    add_line(db, building, date(2026, 10, 5), 35_000, "העברה דירה 1")
    add_line(db, building, date(2026, 11, 17), -180_000, "תשלום ניקיון", expense=cleaning)
    add_line(db, building, date(2026, 12, 2), 70_000, "העברה דירה 2", balance=875_000)
    add_line(db, building, date(2026, 12, 3), -39_000, "חברת החשמל", expense=power)
    stray = add_line(db, building, date(2026, 12, 4), -1_000, None, status="unmatched")
    db.commit()
    return vendor, stray


def test_bank_view_is_built_from_the_bank_lines_only(db, house):
    building = house["building"]
    assert routes_committee.bank_view(db, building.id) == {
        "months": [], "rows": 0, "start": None, "end": None, "in_agorot": 0, "out_agorot": 0, "in_count": 0,
        "out_count": 0, "net_agorot": 0, "identified": 0, "spending": [], "last_month": None}

    vendor, stray = lines_of_three_months(db, building)
    view = routes_committee.bank_view(db, building.id)
    # the month of the last line and the two before it; the August line is counted in the balance only
    assert (view["start"], view["end"], view["rows"]) == (date(2026, 10, 1), date(2026, 12, 4), 5)
    assert [month["key"] for month in view["months"]] == ["2026-12", "2026-11", "2026-10"]
    assert [month["name"] for month in view["months"]] == ["דצמבר 2026", "נובמבר 2026", "אוקטובר 2026"]
    assert (view["in_agorot"], view["out_agorot"], view["net_agorot"]) == (105_000, 220_000, -115_000)
    assert (view["in_count"], view["out_count"], view["identified"]) == (2, 3, 4)
    december = view["months"][0]
    assert (december["in_agorot"], december["out_agorot"]) == (70_000, 40_000)
    assert view["last_month"] == {"name": "דצמבר", "net_agorot": 30_000}
    # newest first, each with the balance the account had after it: opening 10,000.00 and every line since
    flat = [(row["tx"].amount_agorot, row["balance_agorot"], row["day"]) for month in view["months"] for row in month["rows"]]
    assert flat == [(-1_000, 835_000, "4 בדצמבר"), (-39_000, 836_000, "3 בדצמבר"), (70_000, 875_000, "2 בדצמבר"),
                    (-180_000, 805_000, "17 בנובמבר"), (35_000, 985_000, "5 באוקטובר")]
    # paid to: the vendor of the matched expense, else its category, else what the bank wrote
    assert view["spending"] == [{"label": vendor.name, "agorot": 180_000, "percent": 82},
                                {"label": "חשמל", "agorot": 39_000, "percent": 18},
                                {"label": "בלי תיאור", "agorot": 1_000, "percent": 0}]
    assert sum(group["agorot"] for group in view["spending"]) == view["out_agorot"]


def test_bank_view_groups_small_payees_and_crosses_a_year(db, house):
    building = house["building"]
    for index in range(8):
        add_line(db, building, date(2027, 1, 2 + index), -(index + 1) * 1_000, f"ספק {index}", status="ignored")
    add_line(db, building, date(2026, 10, 30), 5_000, "לפני התקופה")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    assert view["start"] == date(2026, 11, 1) and view["rows"] == 8
    assert [group["label"] for group in view["spending"]] == ["ספק 7", "ספק 6", "ספק 5", "ספק 4", "ספק 3", "כל השאר"]
    assert view["spending"][-1]["agorot"] == 1_000 + 2_000 + 3_000
    assert sum(group["agorot"] for group in view["spending"]) == view["out_agorot"] == 36_000


def test_bank_page_shows_the_real_account_and_keeps_every_form(client, db, house):
    building, base = house["building"], house["base"]
    login(client, "0" + house["user"].person.phone_e164[4:])
    empty = client.get(f"{base}/bank", headers=HTML).text
    assert 'class="nd-bank"' in empty and "אין תנועות." in empty and "כל התנועות זוהו." in empty
    assert "data-bk-chart" not in empty and 'class="bk-row' not in empty
    assert f'action="{base}/bank/upload" enctype="multipart/form-data"' in empty
    assert 'name="file" type="file" accept=".csv,.xlsx,.xls" required' in empty

    fresh(db)
    vendor, stray = lines_of_three_months(db, building)
    page = client.get(f"{base}/bank", headers=HTML).text
    # the computed balance: opening 10,000.00 and all six lines
    assert 'data-bk-balance="835000"' in page and "₪8,350.00" in page
    # the account number on the card is the one kept on the building, and nothing else
    assert "045 · 000123456" in page and "284417" not in page
    assert page.count('class="bk-row') == 5 and "ישן, מחוץ לתקופה" not in page
    assert 'data-date="2026-12-02" data-day="2 בדצמבר" data-amt="70000" data-bal="875000"' in page
    assert vendor.name in page and "data-bk-chart" in page
    # the line nobody identified waits with its forms, and its row in the list leads to them
    assert f'id="bk-q-{stray.id}"' in page and f'href="#bk-q-{stray.id}"' in page
    for action in ("match-expense", "ignore"):
        assert f'action="{base}/bank/transactions/{stray.id}/{action}"' in page
    assert f'action="{base}/bank/upload"' in page
    forms = re.findall(r"<form[^>]*>(.*?)</form>", page.split('class="nd-bank"')[1], flags=re.S)
    assert len(forms) == 3 and all('type="hidden" name="csrf_token"' in form for form in forms)
    # the strict policy: nothing inline
    body = page.split('class="nd-bank"')[1]
    assert "<script" not in body and "<style" not in body and " style=" not in body and not re.search(r"\son[a-z]+=", body)

    fresh(db)
    credit = add_line(db, building, date(2026, 12, 5), 35_000, "העברה לא מזוהה", status="unmatched")
    db.commit()
    page = client.get(f"{base}/bank", headers=HTML).text
    assert f'action="{base}/bank/transactions/{credit.id}/match-unit"' in page and "שיוך לדירה" in page
    assert "2 תנועות ממתינות לזיהוי" in page


def test_bank_view_agrees_with_the_reconciliation_to_the_agora(db, house):
    """One line, a refund, a line that does not belong to the books, an unidentified line, sums of
    hundreds of millions and a single agora: the balance after the newest line is the computed bank
    balance of the reconciliation, and every sum is the exact integer sum of the lines."""
    from app.billing import ledger

    building = house["building"]
    add_line(db, building, date(2026, 12, 1), -1, "אגורה אחת")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    assert (view["rows"], view["in_agorot"], view["out_agorot"], view["net_agorot"]) == (1, 0, 1, -1)
    assert view["months"][0]["rows"][0]["balance_agorot"] == ledger.reconcile(db, building.id).bank_balance_agorot == 999_999
    assert view["spending"] == [{"label": "אגורה אחת", "agorot": 1, "percent": 100}]

    amounts = [(date(2026, 12, 2), 98_765_432_109, "העברה גדולה", "auto"), (date(2026, 12, 2), -123_456_789_011, "תשלום גדול", "auto"),
               (date(2026, 12, 3), 4_999, "החזר מספק", "manual"), (date(2026, 12, 3), -7, "עמלה", "ignored"),
               (date(2026, 12, 4), -1, "לא ידוע", "unmatched"), (date(2026, 12, 4), 33, "לא ידוע", "unmatched")]
    for day, amount, description, status in amounts:
        add_line(db, building, day, amount, description, status=status)
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    rec = ledger.reconcile(db, building.id)
    total = 1_000_000 - 1 + sum(amount for _, amount, _, _ in amounts)
    assert total < 0 and rec.bank_balance_agorot == total
    rows = [row for month in view["months"] for row in month["rows"]]
    assert rows[0]["balance_agorot"] == total
    # each balance is the one before it and the line itself, with no rounding anywhere
    for newer, older in zip(rows, rows[1:], strict=False):
        assert newer["balance_agorot"] - newer["tx"].amount_agorot == older["balance_agorot"]
    assert view["in_agorot"] == 98_765_432_109 + 4_999 + 33 and view["in_count"] == 3
    assert view["out_agorot"] == 1 + 123_456_789_011 + 7 + 1 and view["out_count"] == 4
    assert view["net_agorot"] == view["in_agorot"] - view["out_agorot"] == total - 1_000_000
    # identified: every line but the two nobody identified; they are the queue of the page
    assert (view["rows"], view["identified"]) == (7, 5)
    assert sum(group["agorot"] for group in view["spending"]) == view["out_agorot"]
    assert all(isinstance(value, int) for group in view["spending"] for value in (group["agorot"], group["percent"]))


def test_bank_view_percent_rounds_half_up(db, house):
    building = house["building"]
    add_line(db, building, date(2026, 12, 1), -1_000, "א")
    add_line(db, building, date(2026, 12, 1), -7_000, "ב")
    db.commit()
    # 12.5% and 87.5%: a half goes up, as a person rounds
    assert [(g["label"], g["percent"]) for g in routes_committee.bank_view(db, building.id)["spending"]] == [("ב", 88), ("א", 13)]


def test_bank_view_without_an_opening_balance_starts_from_the_first_line(db, house):
    from app.billing import ledger

    building = house["building"]
    building.opening_bank_balance_agorot = None
    add_line(db, building, date(2026, 12, 1), 500, "ראשונה", balance=10_500)
    add_line(db, building, date(2026, 12, 2), -250, "שנייה")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    assert [row["balance_agorot"] for row in view["months"][0]["rows"]] == [10_250, 10_500]
    assert ledger.reconcile(db, building.id).bank_balance_agorot == 10_250


def test_bank_page_sets_a_long_sum_smaller_instead_of_cutting_it(client, db, house):
    building, base = house["building"], house["base"]
    add_line(db, building, date(2026, 12, 1), 150_000_000, "גבייה")
    add_line(db, building, date(2026, 12, 2), -3_456_789_012_345, "תשלום")
    db.commit()
    login(client, "0" + house["user"].person.phone_e164[4:])
    page = client.get(f"{base}/bank", headers=HTML).text
    # the whole sum is on the page, and it carries its length so the stylesheet can fit it
    assert 'class="num up n13">+1,500,000<span class="bk-ag">.00</span>' in page
    assert 'class="num down n18">−34,567,890,123<span class="bk-ag">.45</span>' in page
    assert 'class="num bk-c-amt n19">₪-34,566,380,123.45' in page
    assert 'class="bk-bal xlong"' in page and 'data-bk-balance="-3456638012345"' in page
    css = (Path(routes_committee.__file__).parents[1] / "static" / "nd" / "bank.css").read_text(encoding="utf-8")
    assert all(f".nd-bank .n{length}{{" in css for length in range(9, 25))


def test_bank_account_number_stays_inside_its_own_building(client, db, house):
    base = house["base"]
    other = m.Building(name="הברוש 3", address="הברוש 3", city="חולון", units_count=1, status=m.BuildingStatus.ACTIVE,
                       bank_name="בנק אחר", bank_branch="777", bank_account="99887766")
    db.add(other)
    db.commit()
    login(client, "0" + house["user"].person.phone_e164[4:])
    own = client.get(f"{base}/bank", headers=HTML)
    assert "045 · 000123456" in own.text and "99887766" not in own.text and "777 ·" not in own.text
    # the number is text on the cards only: never in a link, a form or a data attribute
    assert not re.search(r'(href|action|data-[a-z-]+|value)="[^"]*000123456', own.text)
    # a committee member of one building cannot open the bank page of another
    foreign = client.get(f"/dashboard/{other.id}/bank", headers=HTML)
    assert foreign.status_code == 403 and "99887766" not in foreign.text
    client.cookies.clear()
    anonymous = client.get(f"{base}/bank", headers=HTML, follow_redirects=False)
    assert anonymous.status_code in (302, 303, 401) and "000123456" not in anonymous.text
