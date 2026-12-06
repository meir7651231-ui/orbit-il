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
        "out_count": 0, "net_agorot": 0, "identified": 0, "waiting": 0, "ignored": 0, "spending": [],
        "spending_agorot": 0, "ignored_out_agorot": 0, "ignored_out_count": 0, "last_month": None,
        "future": 0, "all_waiting": 0, "all_ignored": 0}

    vendor, stray = lines_of_three_months(db, building)
    view = routes_committee.bank_view(db, building.id)
    # the month of the last line and the two before it; the August line is counted in the balance only
    assert (view["start"], view["end"], view["rows"]) == (date(2026, 10, 1), date(2026, 12, 4), 5)
    assert [month["key"] for month in view["months"]] == ["2026-12", "2026-11", "2026-10"]
    assert [month["name"] for month in view["months"]] == ["דצמבר 2026", "נובמבר 2026", "אוקטובר 2026"]
    assert (view["in_agorot"], view["out_agorot"], view["net_agorot"]) == (105_000, 220_000, -115_000)
    assert (view["in_count"], view["out_count"], view["identified"]) == (2, 3, 4)
    assert (view["waiting"], view["ignored"], view["future"]) == (1, 0, 0)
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
    timeutil.set_clock(lambda: local(2027, 1, 20, 11))      # the January lines are in the past
    for index in range(8):
        add_line(db, building, date(2027, 1, 2 + index), -(index + 1) * 1_000, f"ספק {index}")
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
    # identified: the lines matched to a unit or an expense. The two nobody identified are the queue
    # of the page; the one marked as not belonging to the books is counted on its own, as the
    # reconciliation counts it (not identified), and its 7 agorot are not "where the money went"
    assert (view["rows"], view["identified"], view["waiting"], view["ignored"]) == (7, 4, 2, 1)
    assert view["waiting"] + view["ignored"] == rec.unmatched_bank_lines == 3
    assert (view["ignored_out_count"], view["ignored_out_agorot"]) == (1, 7)
    assert sum(group["agorot"] for group in view["spending"]) == view["spending_agorot"] == view["out_agorot"] - 7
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


# ---- lines dated in the future: left out of everything, as the reconciliation leaves them out ----
def test_future_dated_lines_are_left_out_of_everything_and_counted(db, house):
    from app.billing import ledger

    building = house["building"]                 # the clock of the fixture: 20 December 2026
    vendor, stray = lines_of_three_months(db, building)
    before = routes_committee.bank_view(db, building.id)
    add_line(db, building, date(2026, 12, 20), 10_000, "של היום")
    db.commit()
    today_in = routes_committee.bank_view(db, building.id)
    # a line dated today is part of the page
    assert (today_in["rows"], today_in["end"], today_in["future"]) == (6, date(2026, 12, 20), 0)

    add_line(db, building, date(2026, 12, 21), 500_000, "מחר, זכות", balance=9_999_999)
    add_line(db, building, date(2027, 2, 1), -77_000, "שיק דחוי לספק", status="unmatched")
    add_line(db, building, date(2027, 2, 2), -3_000, "עתידי שסומן", status="ignored")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    rec = ledger.reconcile(db, building.id)
    assert view["future"] == 3
    # nothing else moved: the window, the months, the sums, the counts and who was paid
    for key in ("months", "rows", "start", "end", "in_agorot", "out_agorot", "in_count", "out_count", "net_agorot",
                "identified", "waiting", "ignored", "spending", "spending_agorot", "last_month", "all_waiting", "all_ignored"):
        assert view[key] == today_in[key], key
    assert view["end"] == date(2026, 12, 20) and view["start"] == date(2026, 10, 1)
    assert "שיק דחוי לספק" not in [group["label"] for group in view["spending"]]
    # the newest row of the list carries the balance of the headline: the reconciliation's
    newest = view["months"][0]["rows"][0]
    assert newest["tx"].description == "של היום"
    assert newest["balance_agorot"] == rec.bank_balance_agorot == 835_000 + 10_000
    assert view["waiting"] == rec.unmatched_bank_lines == before["waiting"] == 1

    # when the day comes the line is there
    timeutil.set_clock(lambda: local(2026, 12, 21, 9))
    later = routes_committee.bank_view(db, building.id)
    assert (later["future"], later["rows"], later["end"]) == (2, 7, date(2026, 12, 21))
    assert later["months"][0]["rows"][0]["balance_agorot"] == ledger.reconcile(db, building.id).bank_balance_agorot == 1_345_000


def test_only_future_lines_is_an_empty_page_that_says_so(client, db, house):
    building, base = house["building"], house["base"]
    add_line(db, building, date(2027, 1, 5), -40_000, "עתידי בלבד", status="unmatched")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    assert (view["rows"], view["months"], view["future"], view["spending"]) == (0, [], 1, [])
    login(client, "0" + house["user"].person.phone_e164[4:])
    page = client.get(f"{base}/bank", headers=HTML).text
    assert "תנועה אחת בתאריך עתידי אינה נכללת" in page and "עתידי בלבד" not in page
    assert 'data-bk-balance="1000000"' in page and "אין תנועות." in page and 'class="bk-row' not in page
    assert "/transactions/" not in page and "כל התנועות זוהו." in page


def test_bank_page_headline_list_and_queue_agree_when_lines_are_future_dated(client, db, house):
    building, base = house["building"], house["base"]
    vendor, stray = lines_of_three_months(db, building)
    future_credit = add_line(db, building, date(2026, 12, 28), 500_000, "העברה עתידית", status="unmatched")
    future_debit = add_line(db, building, date(2027, 1, 3), -77_000, "שיק דחוי", status="unmatched")
    db.commit()
    login(client, "0" + house["user"].person.phone_e164[4:])
    page = client.get(f"{base}/bank", headers=HTML).text
    # the headline, the card and the newest row of the list say the same balance
    assert 'data-bk-balance="835000"' in page and "₪8,350.00" in page
    first_row = re.search(r'<li class="bk-row[^>]*>', page).group(0)
    assert 'data-date="2026-12-04"' in first_row and 'data-bal="835000"' in first_row
    assert page.count('class="bk-row') == 5
    # the future lines are nowhere: not in the list, not in the queue, not in the chart's data, not in the sums
    for gone in ("העברה עתידית", "שיק דחוי", f"bk-tx-{future_credit.id}", f"bk-q-{future_debit.id}", "2026-12-28", "2027-01-03",
                 f"/transactions/{future_credit.id}/", f"/transactions/{future_debit.id}/"):
        assert gone not in page, gone
    assert 'class="num up n9">+1,050<span class="bk-ag">.00</span>' in page          # 350 + 700 came in, not 5,000 more
    assert "תנועה אחת ממתינה לזיהוי" in page and "3 תנועות ממתינות" not in page
    # and the page says so, in words, next to the balance and under the reconciliation
    assert page.count("תנועות בתאריך עתידי אינן נכללות") == 2 and 'id="bk-future"' in page and 'href="#bk-future"' in page
    assert "מוצגות התנועות מ-" in page and "4.12.2026" in page
    # the statement is not said to cover days that have not come
    assert "28.12.2026" not in page and "3.1.2027" not in page

    # no future lines: no such sentence
    fresh(db)
    for line in (future_credit, future_debit):
        db.delete(db.get(m.BankTransaction, line.id))
    db.commit()
    assert "בתאריך עתידי" not in client.get(f"{base}/bank", headers=HTML).text


# ---- a line marked as not belonging to the books: one truth, the reconciliation's ----------------
def test_ignored_line_is_not_identified_anywhere_and_is_not_where_the_money_went(client, db, house):
    from app.billing import bank_import, ledger

    building, base = house["building"], house["base"]
    vendor, stray = lines_of_three_months(db, building)
    transfer = add_line(db, building, date(2026, 12, 6), -250_000, "העברה לפיקדון הבניין", status="unmatched")
    db.commit()
    bank_import.ignore_transaction(db, building.id, transfer.id, "העברה בין חשבונות הבניין")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    rec = ledger.reconcile(db, building.id)
    # it is a bank movement: in the balance, in what went out, in the list
    assert rec.bank_balance_agorot == 835_000 - 250_000 == view["months"][0]["rows"][0]["balance_agorot"]
    assert (view["rows"], view["out_agorot"], view["out_count"]) == (6, 470_000, 4)
    # it is not identified, here as in the reconciliation: 4 matched, 1 waiting, 1 marked
    assert (view["identified"], view["waiting"], view["ignored"]) == (4, 1, 1)
    assert view["identified"] + view["waiting"] + view["ignored"] == view["rows"]
    assert rec.unmatched_bank_lines == view["all_waiting"] + view["all_ignored"] == 2
    assert rec.unmatched_bank_agorot == -1_000 - 250_000
    # and it is not an expense of the building
    assert "העברה לפיקדון הבניין" not in [group["label"] for group in view["spending"]]
    assert (view["spending_agorot"], view["ignored_out_agorot"], view["ignored_out_count"]) == (220_000, 250_000, 1)
    assert sum(group["agorot"] for group in view["spending"]) == 220_000
    assert [group["percent"] for group in view["spending"]] == [82, 18, 0]

    login(client, "0" + house["user"].person.phone_e164[4:])
    page = client.get(f"{base}/bank", headers=HTML).text
    tile = page.split("תנועות שזוהו")[1].split("</div>")[0]
    assert '<span class="num">4</span> <small>מתוך <span class="num">6</span>' in tile
    assert "תנועה אחת ממתינה לזיהוי · תנועה אחת סומנה כלא שייכת לפנקס" in tile
    # the reconciliation counts the same two lines and names them the same way
    facts = page.split('class="bk-facts"')[1].split("</dl>")[0]
    assert "תנועות בבנק שאינן בפנקס" in facts and '<span class="num">(2)</span>' in facts
    assert "אחת ממתינה לזיהוי · אחת סומנה כלא שייכת לפנקס" in facts and "תנועות שלא זוהו" not in page
    # its row says what it is and offers no form; the queue holds only the line that waits
    row = page.split(f'id="bk-tx-{transfer.id}"')[1].split("</li>")[0]
    assert "לא שייכת לפנקס" in row and "href=" not in row
    assert f"/transactions/{transfer.id}/" not in page and f'id="bk-q-{stray.id}"' in page
    # where the money went: without it, and saying so
    donut = page.split('id="sp-h"')[1].split("</section>")[0]
    assert 'data-total="220000"' in donut and "העברה לפיקדון הבניין" not in donut
    assert "לא כולל תנועה אחת שסומנה כלא שייכת לפנקס" in donut and "2,500.00 ₪" in donut

    # when nothing waits, the page does not claim that everything was identified
    fresh(db)
    db.get(m.BankTransaction, stray.id).match_status = m.BankMatchStatus.IGNORED
    db.commit()
    page = client.get(f"{base}/bank", headers=HTML).text
    assert "אין תנועה שממתינה לזיהוי. 2 תנועות סומנו כלא שייכות לפנקס." in page and "כל התנועות זוהו." not in page
    assert "2 סומנו כלא שייכות לפנקס" in page.split("תנועות שזוהו")[1].split("</div>")[0]


def test_only_ignored_debits_leave_where_the_money_went_empty(db, house):
    building = house["building"]
    add_line(db, building, date(2026, 12, 1), -5_000, "תיקון של הבנק", status="ignored")
    db.commit()
    view = routes_committee.bank_view(db, building.id)
    assert (view["out_agorot"], view["spending"], view["spending_agorot"], view["ignored_out_agorot"]) == (5_000, [], 0, 5_000)
    assert (view["identified"], view["ignored"], view["rows"]) == (0, 1, 1)


# ---- the journey through the handlers: a statement file with a future line, then the three manual actions ----
def test_upload_with_a_future_line_then_identify_by_hand(client, db, house):
    from app.billing import ledger

    building, base = house["building"], house["base"]
    # two approved expenses of the same sum: the file cannot tell which one the bank line paid
    expense = m.Expense(building_id=building.id, vendor_id=None, category="gardening", amount_agorot=45_000, status="approved")
    db.add_all([expense, m.Expense(building_id=building.id, vendor_id=None, category="cleaning", amount_agorot=45_000, status="approved")])
    db.commit()
    login(client, "0" + house["user"].person.phone_e164[4:])
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get(f"{base}/bank", headers=HTML).text).group(1)
    statement = ("תאריך,תיאור,אסמכתא,זכות,חובה\n"
                 "10/12/2026,הפקדה לא מזוהה,501,350.00,\n"
                 "11/12/2026,גינון,502,,450.00\n"
                 "12/12/2026,העברה לחיסכון,503,,1000.00\n"
                 "05/01/2027,שיק דחוי,504,,123.45\n").encode("utf-8-sig")
    done = client.post(f"{base}/bank/upload", data={"csrf_token": token}, files={"file": ("dec.csv", statement, "text/csv")},
                       headers=HTML, follow_redirects=True)
    assert done.status_code == 200 and "דף הבנק נקלט: 4 תנועות חדשות" in done.text
    # the message counts as the page does: three lines wait, the post-dated cheque is said apart
    assert "זוהו אוטומטית 0; ממתינות לזיהוי ידני 3. תנועה אחת בתאריך עתידי תיכלל כשיגיע התאריך שלה." in done.text
    assert "3 תנועות ממתינות לזיהוי" in done.text
    fresh(db)
    lines = {t.reference: t for t in db.scalars(select(m.BankTransaction).where(m.BankTransaction.building_id == building.id))}
    assert len(lines) == 4
    page = done.text
    assert "תנועה אחת בתאריך עתידי אינה נכללת" in page and "שיק דחוי" not in page
    assert page.count('class="bk-row') == 3 and 'data-bk-balance="890000"' in page            # 10,000 + 350 - 450 - 1,000
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id).order_by(m.Unit.id))

    def act(path, **form):
        return client.post(f"{base}/bank/transactions/{path}", data={"csrf_token": token, **form}, headers=HTML, follow_redirects=True).text

    assert "ונרשם תשלום עם קבלה" in act(f"{lines['501'].id}/match-unit", unit_id=str(unit.id))
    got = act(f"{lines['502'].id}/match-expense", expense_id=str(expense.id))
    assert "התנועה שויכה להוצאה." in got, re.findall(r"class=\"notice[^<]*<[^<]*", got)
    assert "צריך לכתוב למה" in act(f"{lines['503'].id}/ignore", reason=" ")
    page = act(f"{lines['503'].id}/ignore", reason="העברה בין חשבונות הבניין")
    assert "התנועה סומנה כלא שייכת לפנקס." in page
    fresh(db)
    view = routes_committee.bank_view(db, building.id)
    rec = ledger.reconcile(db, building.id)
    assert (view["identified"], view["waiting"], view["ignored"], view["future"]) == (2, 0, 1, 1)
    assert rec.balanced and rec.unmatched_bank_lines == 1 and rec.bank_balance_agorot == 890_000
    assert [group["label"] for group in view["spending"]] == ["גינון"] and view["spending_agorot"] == 45_000
    assert "אין תנועה שממתינה לזיהוי. תנועה אחת סומנה כלא שייכת לפנקס." in page and "/transactions/" not in page

    # a file that is not a statement: said clearly, and nothing is kept from it
    bad = client.post(f"{base}/bank/upload", data={"csrf_token": token}, files={"file": ("x.csv", "שלום,עולם\n1,2\n".encode(), "text/csv")},
                      headers=HTML, follow_redirects=True).text
    assert "הקובץ לא נקלט, ולא נשמר ממנו דבר" in bad and "לא זוהו עמודות תאריך, תיאור וסכום" in bad
    # the screen has no form for mapping columns by hand, so it does not offer one
    assert "מיפוי עמודות" not in bad and "עם שורת הכותרות" in bad
    rows = "תאריך,תיאור,סכום\n" + "".join(f"0{day}/12/2026,שורה,לא מספר\n" for day in range(1, 8))
    broken = client.post(f"{base}/bank/upload", data={"csrf_token": token}, files={"file": ("y.csv", rows.encode(), "text/csv")},
                         headers=HTML, follow_redirects=True).text
    assert "שורה 2: סכום לא תקין" in broken and "שורה 6: סכום לא תקין" in broken and "שורה 7" not in broken and "(ועוד 2 שגיאות)" in broken
    wrong = client.post(f"{base}/bank/upload", data={"csrf_token": token}, files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
                        headers=HTML, follow_redirects=True).text
    assert "אפשר להעלות קובץ CSV או Excel שהורד מאתר הבנק." in wrong
    fresh(db)
    assert len(list(db.scalars(select(m.BankTransaction).where(m.BankTransaction.building_id == building.id)))) == 4


def test_the_home_page_and_the_reminder_do_not_count_lines_that_are_dated_ahead(db, house):
    """The bank page leaves future-dated lines out; the count of lines that wait for a person on the
    home page and on the company's list, and the date the statement is said to cover, must agree with it."""
    from app.billing import bank_import
    from app.dashboard import alerts

    building = house["building"]                 # the clock of the fixture: 20 December 2026
    add_line(db, building, date(2026, 12, 18), 35_000, "העברה לא מזוהה", status="unmatched")
    add_line(db, building, date(2027, 1, 3), -77_000, "שיק דחוי", status="unmatched")
    db.commit()
    assert len(bank_import.unmatched_queue(db, building.id)) == 2
    assert [tx.description for tx in bank_import.waiting_queue(db, building.id)] == ["העברה לא מזוהה"]
    assert routes_committee.bank_view(db, building.id)["waiting"] == len(bank_import.waiting_queue(db, building.id))
    assert alerts.statement_status(db, building.id)["covered_through"] == date(2026, 12, 20)
