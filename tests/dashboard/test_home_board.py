"""The home screen (new design): the board rows and the keys come from real records only."""
from __future__ import annotations

import re
from datetime import date, time, timedelta

from sqlalchemy import select

from app.billing import bank_import, common, ledger
from app.core import models as m
from app.core.timeutil import local_to_utc, local_today, period_of, utcnow
from app.dashboard import alerts, home_board
from app.dashboard.routes_committee import waiting_for_committee
from app.dispatch import recurring, sla
from tests.dashboard.conftest import HTML, login

CHAIR = "0501234567"


def board(db, building, **changes) -> dict:
    """home_board.build() with the same arguments the overview handler gives it."""
    period = period_of(local_today())
    collection = ledger.collection_status(db, building.id, period)
    if collection.charged_agorot == 0:
        collection = ledger.collection_status(db, building.id, common.shift_period(period, -1))
    args = dict(
        reconciliation=ledger.reconcile(db, building.id), collection=collection, tickets=sla.overview(db, building.id),
        waiting=waiting_for_committee(db, None, building.id), statement=alerts.statement_status(db, building.id),
        blocked_reports=alerts.blocked_reports(db, building.id),
        ladder_errors=alerts.ladder_errors(db, building_id=building.id),
        unmatched=len(bank_import.unmatched_queue(db, building.id)),
        committee=list(db.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id))))
    args.update(changes)
    return home_board.build(db, building, f"/dashboard/{building.id}", **args)


def test_fit_cuts_on_a_word_boundary_and_never_exceeds_the_width():
    assert home_board.fit("הוצאה ביטוח מבנה", 17) == "הוצאה ביטוח מבנה"
    assert home_board.fit("הוצאה ביטוח מבנה", 15) == "הוצאה ביטוח"
    assert home_board.fit("  רווחים   כפולים ", 30) == "רווחים כפולים"
    assert len(home_board.fit("מילהארוכהמאודבלירווחיםבכלל", 8)) == 8
    assert home_board.fit(None, 5) == ""


def test_rows_are_the_buildings_real_open_items(db, demo):
    home = board(db, demo)
    by_text = {row["text"]: row for row in home["all_rows"]}
    waiting = waiting_for_committee(db, None, demo.id)
    # everything that waits for the committee is a red row that leads to its own page
    for item in waiting["tickets"]:
        row = by_text[f"הצעה לקריאה {item['ticket_id']}"]
        assert row["colour"] == "r" and row["state"] == "לאישור" and row["href"].endswith(f"/tickets/{item['ticket_id']}")
    for letter in waiting["letters"]:
        row = by_text[f"מכתב לדירה {letter['unit'].number}"]
        assert row["colour"] == "r" and row["state"] == "לחתימה" and row["key"] == "debt"
    assert sum(row["count"] for row in home["all_rows"] if row["key"] == "expenses") == len(waiting["expenses"]) >= 1
    assert any(row["key"] == "reports" and row["state"] == "חסום" for row in home["all_rows"])
    # every open ticket is on the board exactly once
    open_ids = {t["ticket_id"] for t in sla.overview(db, demo.id)["tickets"]}
    shown = [int(re.search(r"\d+", row["label"]).group()) for row in home["all_rows"] if row["key"] == "calls"]
    assert sorted(shown) == sorted(open_ids)
    # red first, the board shows at most MAX_ROWS and says how many it left out
    colours = [row["colour"] for row in home["all_rows"]]
    assert colours == sorted(colours, key=lambda c: home_board._RANK[c])
    assert home["rows"] == home["all_rows"][:home_board.MAX_ROWS]
    assert home["hidden_rows"] == len(home["all_rows"]) - len(home["rows"])
    for row in home["all_rows"]:
        assert len(row["time"]) <= home_board.TIME_W and len(row["text"]) <= home_board.TEXT_W
        assert len(row["short"]) <= home_board.TEXT_W_PHONE and len(row["state"]) <= home_board.STATE_W
        assert row["href"].startswith(f"/dashboard/{demo.id}") and row["label"]


def test_keys_are_the_committee_screens_with_their_real_status(client, db, demo):
    home = board(db, demo)
    keys = {key["id"]: key for key in home["keys"]}
    assert [key["number"] for key in home["keys"]] == [f"{n:02d}" for n in range(1, 13)]
    login(client, CHAIR)
    for key in home["keys"]:                                       # every key opens a real page
        assert client.get(key["href"], headers=HTML).status_code == 200, key["id"]
    waiting = waiting_for_committee(db, None, demo.id)
    assert keys["calls"]["level"] == "alert" and keys["calls"]["state"] == f"{len(waiting['tickets'])} לאישור"
    assert keys["debt"]["level"] == "alert" and keys["debt"]["state"] == "מכתב לחתימה"
    assert keys["expenses"]["level"] == "alert" and keys["reports"]["level"] == "alert"
    # the seed has an approved expense that is in no payment list yet: the payment-lists screen offers it
    unlisted = home_board.approved_unlisted(db, demo.id)
    assert unlisted and keys["batches"]["level"] == "warn" and keys["batches"]["state"] == f"{len(unlisted)} לרשימה"
    assert keys["export"]["level"] == ""
    assert keys["bank"]["state"] == f"{common.ils(ledger.reconcile(db, demo.id).bank_balance_agorot)} ₪"
    assert keys["bank"]["level"] == "warn"                         # no bank statement was uploaded yet
    assert home["waiting_keys"] == sum(1 for key in home["keys"] if key["level"] == "alert")


def test_a_quiet_building_has_no_red_key_and_no_invented_rows(db, demo):
    quiet = {"tickets": [], "expenses": [], "letters": [], "batches": [], "count": 0}
    home = board(db, demo, waiting=quiet, blocked_reports=[], ladder_errors=[], unmatched=0,
                 tickets={"open": 0, "overdue": 0, "tickets": []}, statement={"reminder": False})
    assert all(row["colour"] != "r" for row in home["all_rows"])
    keys = {key["id"]: key for key in home["keys"]}
    assert keys["calls"]["state"] == "אין פתוחות" and keys["calls"]["level"] == ""
    assert keys["expenses"]["state"] == "אין ממתינות" and keys["reports"]["level"] == ""
    assert home["waiting_keys"] == 0 and home["blank_rows"] == home_board.MIN_ROWS - len(home["rows"])


def test_a_payment_received_today_and_a_ticket_closed_today_show_in_green(db, demo):
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id).order_by(m.Unit.id))
    before = len(home_board.payments_today(db, demo.id, local_today()))
    db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=35000, method=m.PaymentMethod.CHEQUE,
                     source=m.PaymentSource.MANUAL, received_at=utcnow()))
    db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=-35000, method=m.PaymentMethod.CHEQUE,
                     source=m.PaymentSource.MANUAL, received_at=utcnow()))                 # a reversal is not income
    db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=1000, method=m.PaymentMethod.CHEQUE,
                     source=m.PaymentSource.MANUAL, received_at=utcnow() - timedelta(days=2)))   # not today
    db.add(m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.CLOSED, closed_at=utcnow()))
    db.flush()
    assert len(home_board.payments_today(db, demo.id, local_today())) == before + 1
    quiet = {"tickets": [], "expenses": [], "letters": [], "batches": [], "count": 0}
    home = board(db, demo, waiting=quiet, blocked_reports=[], tickets={"open": 0, "overdue": 0, "tickets": []},
                 statement={"reminder": False}, unmatched=0)
    green = [row for row in home["all_rows"] if row["colour"] == "g"]
    assert any(row["text"] == f"דירה {unit.number} שילמה" and row["state"] == "התקבל" for row in green)
    assert any(row["state"] == "נסגרה" and row["key"] == "calls" for row in green)
    db.rollback()


def test_the_page_carries_the_board_the_keys_and_everything_the_overview_had(client, db, demo):
    login(client, CHAIR)
    base = f"/dashboard/{demo.id}"
    page = client.get(base, headers=HTML).text
    assert 'class="nd-home"' in page and "היום בבניין" in page
    assert "<style" not in page and " style=" not in page and "onclick" not in page        # the CSP allows none of these
    home = board(db, demo)
    for row in home["rows"]:
        assert f'data-x="{row["text"]}"' in page and f'href="{row["href"]}"' in page
    for key in home["keys"]:
        assert f'data-key="{key["id"]}"' in page and f'id="ndh-card-{key["id"]}"' in page and key["state"] in page
    # what the old overview showed is still there: figures, approvals with their links, tickets, committee, limits, 3D
    for text in ("יתרת חשבון הבנק", "גבייה,", "חוב בפיגור", "ממתין לאישור הנציגות", "הצעת מחיר, קריאה 5", "להשוואה ולאישור",
                 "לקריאת המכתב ולאישור", "לאישור ההוצאה", "מורשה לאשר", "מורשה חתימה בבנק", "תקרות ההוצאה",
                 "סגירת", "לרשימת הפערים", f'data-b3d="{base}/model.json"'):
        assert text in page, text
    for path in ("/units", "/billing", "/debtors", "/tickets", "/expenses", "/payment-batches", "/bank", "/vendors",
                 "/documents", "/reports", "/export", "/setup"):
        assert f'href="{base}{path}"' in page, path


QUIET = {"tickets": [], "expenses": [], "letters": [], "batches": [], "count": 0}


def ticket_row(ticket_id: int, *, status: str = "new", urgency: str = "normal", overdue: bool = False, opened_at=None) -> dict:
    """One entry of sla.overview()["tickets"]."""
    return {"ticket_id": ticket_id, "category": "plumbing", "urgency": urgency, "status": status, "stage": status,
            "summary": f"תקלה {ticket_id}", "opened_at": opened_at or utcnow(), "deadline": utcnow(), "overdue": overdue,
            "vendor_name": None, "scheduled_for": None}


def test_approved_expenses_that_wait_for_a_payment_list_light_the_payments_key(db, demo):
    for expense in home_board.approved_unlisted(db, demo.id):
        expense.status = m.ExpenseStatus.PAID
    db.flush()
    home = board(db, demo)
    key = {k["id"]: k for k in home["keys"]}["batches"]
    assert key["level"] == "" and key["state"] == "אין רשימה פתוחה" and not any(r["key"] == "batches" for r in home["all_rows"])
    db.add(m.Expense(building_id=demo.id, category="גינון", amount_agorot=60_000, status=m.ExpenseStatus.APPROVED))
    db.flush()
    home = board(db, demo)
    key = {k["id"]: k for k in home["keys"]}["batches"]
    row = next(r for r in home["all_rows"] if r["key"] == "batches")
    assert key["level"] == "warn" and key["state"] == "1 לרשימה" and "600.00" in key["lines"][0]
    assert row["colour"] == "y" and row["state"] == "לרשימה" and row["href"].endswith("/payment-batches")
    # a list that waits for the bank still comes first on the tag
    waiting = dict(QUIET, batches=[m.PaymentBatch(id=77, building_id=demo.id, total_agorot=60_000)], count=1)
    key = {k["id"]: k for k in board(db, demo, waiting=waiting)["keys"]}["batches"]
    assert key["level"] == "alert" and key["state"] == "רשימה לביצוע"
    db.rollback()


def test_an_emergency_is_never_cut_off_the_board(db, demo):
    old = utcnow() - timedelta(days=20)
    rows = [ticket_row(900 + n, overdue=True, opened_at=old + timedelta(hours=n)) for n in range(12)]
    rows.append(ticket_row(950, urgency="emergency", status="assigned"))               # opened a moment ago, the newest red row
    home = board(db, demo, tickets={"open": len(rows), "overdue": 12, "tickets": rows})
    assert len([r for r in home["all_rows"] if r["colour"] == "r"]) > home_board.MAX_ROWS
    first = home["rows"][0]
    assert first["href"].endswith("/tickets/950") and first["state"] == "חירום" and first["colour"] == "r"
    assert home["hidden_rows"] == len(home["all_rows"]) - home_board.MAX_ROWS
    # an open emergency makes the calls key red even when nothing is late and nothing waits for approval
    calm = board(db, demo, waiting=QUIET, tickets={"open": 1, "overdue": 0, "tickets": [rows[-1]]})
    key = {k["id"]: k for k in calm["keys"]}["calls"]
    assert key["level"] == "alert" and key["state"] == "קריאת חירום"


def test_every_ticket_status_has_a_hebrew_word_on_the_board(db, demo):
    final = {m.TicketStatus.CLOSED, m.TicketStatus.CANCELLED}
    rows = [ticket_row(800 + n, status=status.value) for n, status in enumerate(m.TicketStatus) if status not in final]
    rows.append(ticket_row(899, status="a_status_of_the_future"))
    home = board(db, demo, waiting=QUIET, tickets={"open": len(rows), "overdue": 0, "tickets": rows})
    for row in home["all_rows"]:
        assert not re.search(r"[A-Za-z_]", row["state"] + row["text"] + row["label"]), row
    assert next(r for r in home["all_rows"] if r["href"].endswith("/tickets/899"))["state"] == "פתוחה"


def test_a_reversed_payment_is_not_income_and_a_bank_line_shows_no_hour_before_its_hour(db, demo):
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id).order_by(m.Unit.id))
    today = local_today()
    before = len(home_board.payments_today(db, demo.id, today))
    paid = m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=35000, method=m.PaymentMethod.CHEQUE,
                     source=m.PaymentSource.MANUAL, received_at=utcnow())
    db.add(paid)
    db.flush()
    assert len(home_board.payments_today(db, demo.id, today)) == before + 1
    db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=-35000, method=m.PaymentMethod.CHEQUE,
                     source=m.PaymentSource.MANUAL, received_at=utcnow(), provider_payment_id=f"reversal:{paid.id}"))
    db.flush()
    assert len(home_board.payments_today(db, demo.id, today)) == before
    # a transfer from a bank statement is recorded at noon of its day; at 09:00 the board must not say "12:00"
    db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=1234, method=m.PaymentMethod.BANK_TRANSFER,
                     source=m.PaymentSource.BANK_MATCH, received_at=local_to_utc(today, time(12, 0))))
    db.flush()
    morning = board(db, demo, waiting=QUIET, now=local_to_utc(today, time(9, 0)))
    evening = board(db, demo, waiting=QUIET, now=local_to_utc(today, time(18, 0)))
    def row_of(home):
        return next(r for r in home["all_rows"] if "12.34" in r["label"])
    assert row_of(morning)["time"] == "" and row_of(evening)["time"] == "12:00"
    db.rollback()


def test_today_is_the_local_day_also_around_midnight_and_when_the_clock_changes(db, demo):
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id).order_by(m.Unit.id))
    day = date(2026, 10, 25)                                    # Israel moves the clock back: this day is 25 hours long
    since, until = home_board._local_day(day)
    assert until - since == timedelta(hours=25)
    spring = home_board._local_day(date(2026, 3, 27))           # and this one 23
    assert spring[1] - spring[0] == timedelta(hours=23)
    for moment in (since - timedelta(seconds=1), since, until - timedelta(seconds=1), until):
        db.add(m.Payment(building_id=demo.id, unit_id=unit.id, amount_agorot=777, method=m.PaymentMethod.CHEQUE,
                         source=m.PaymentSource.MANUAL, received_at=moment))
    db.add(m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.CLOSED, closed_at=until - timedelta(minutes=5)))
    db.add(m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.CLOSED, closed_at=until + timedelta(minutes=5)))
    db.flush()
    assert [p["at"] for p in home_board.payments_today(db, demo.id, day) if p["amount_agorot"] == 777] == [since, until - timedelta(seconds=1)]
    assert len(home_board.closed_today(db, demo.id, day)) == 1
    # five minutes after local midnight the board speaks about the new day
    home = board(db, demo, waiting=QUIET, now=until + timedelta(minutes=6))
    assert home["clock"] == "00:06" and sum(1 for r in home["all_rows"] if r["state"] == "נסגרה") == 1
    db.rollback()


def test_a_duplicate_report_that_was_merged_is_not_a_ticket_closed_today(db, demo):
    parent = db.scalar(select(m.Ticket).where(m.Ticket.building_id == demo.id).order_by(m.Ticket.id))
    before = len(home_board.closed_today(db, demo.id, local_today()))
    db.add(m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.CLOSED, closed_at=utcnow(),
                    parent_ticket_id=parent.id))
    db.flush()
    assert len(home_board.closed_today(db, demo.id, local_today())) == before
    db.rollback()


def test_periodic_tasks_follow_the_same_rule_as_the_tasks_screen(db, demo):
    today = local_today()
    late = m.RecurringTask(building_id=demo.id, title="בדיקת גלאי עשן", rrule="FREQ=MONTHLY", next_due=today - timedelta(days=2))
    edge = m.RecurringTask(building_id=demo.id, title="ניקוי חניון", rrule="FREQ=MONTHLY", next_due=today + timedelta(days=home_board.UPCOMING_DAYS))
    far = m.RecurringTask(building_id=demo.id, title="בדיקת גג", rrule="FREQ=MONTHLY", next_due=today + timedelta(days=home_board.UPCOMING_DAYS + 1))
    paused = m.RecurringTask(building_id=demo.id, title="מושהית", rrule="FREQ=MONTHLY", next_due=today, paused=True)
    busy = m.RecurringTask(building_id=demo.id, title="כבר נפתחה קריאה", rrule="FREQ=MONTHLY", next_due=today)
    db.add_all([late, edge, far, paused, busy])
    db.flush()
    ticket = m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.ASSIGNED)
    db.add(ticket)
    db.flush()
    db.add(m.TicketEvent(ticket_id=ticket.id, type="opened", data_json={"recurring_task_id": busy.id}))
    db.flush()
    open_ids = [t["ticket_id"] for t in sla.overview(db, demo.id)["tickets"]]
    mine = home_board.upcoming_tasks(db, demo.id, today, open_ids)
    theirs = [t for t in recurring.schedule(db, demo.id) if t["next_due"] is not None
              and t["next_due"] <= today + timedelta(days=home_board.UPCOMING_DAYS) and t["open_ticket_id"] is None]
    assert [t["task_id"] for t in mine] == [t["task_id"] for t in theirs]
    ids = {t["task_id"] for t in mine}
    assert late.id in ids and edge.id in ids and not ids & {far.id, paused.id, busy.id}
    home = board(db, demo)
    assert next(r for r in home["all_rows"] if r["text"] == "בדיקת גלאי עשן")["state"] == "באיחור"
    assert {k["id"]: k for k in home["keys"]}["setup"]["level"] == "warn"
    db.rollback()


def test_vendors_key_marks_what_the_vendors_screen_marks(db, demo):
    today = local_today()
    vendors = [link.vendor for link in db.scalars(select(m.BuildingVendor).where(m.BuildingVendor.building_id == demo.id))]
    for vendor in vendors:
        vendor.license_expiry = vendor.insurance_expiry = today + timedelta(days=home_board.EXPIRY_DAYS + 1)
    db.flush()
    key = {k["id"]: k for k in board(db, demo)["keys"]}["vendors"]
    assert key["level"] == "" and key["state"] == f"{len({v.id for v in vendors})} ספקים"
    vendors[0].insurance_expiry = today + timedelta(days=home_board.EXPIRY_DAYS)          # exactly on the limit: "יפוג בקרוב"
    vendors[1].license_expiry = today - timedelta(days=1)                                 # ended
    vendors[2].insurance_expiry = None                                                    # "לא הוזן"
    db.flush()
    figures = home_board.vendor_figures(db, demo.id, today)
    assert figures["expiring"] == 2 and figures["uninsured"] == 1
    key = {k["id"]: k for k in board(db, demo)["keys"]}["vendors"]
    assert key["level"] == "warn" and key["state"] == "2 לחידוש" and any("לא הוזן" in line for line in key["lines"])
    vendors[0].insurance_expiry = vendors[1].license_expiry = today + timedelta(days=90)
    db.flush()
    key = {k["id"]: k for k in board(db, demo)["keys"]}["vendors"]
    assert key["level"] == "warn" and key["state"] == "1 בלי ביטוח"
    db.rollback()


def test_the_board_does_not_ask_the_database_once_per_task_and_ticket(db, demo):
    from sqlalchemy import event

    def count() -> int:
        seen: list[str] = []

        def note(conn, cursor, statement, *rest):
            seen.append(statement)

        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", note)
        try:
            home_board.upcoming_tasks(db, demo.id, local_today(), [t["ticket_id"] for t in tickets])
            home_board.vendor_figures(db, demo.id, local_today())
        finally:
            event.remove(engine, "before_cursor_execute", note)
        return len(seen)

    tickets = sla.overview(db, demo.id)["tickets"]
    small = count()
    for n in range(15):
        db.add(m.RecurringTask(building_id=demo.id, title=f"משימה {n}", rrule="FREQ=WEEKLY", next_due=local_today()))
        db.add(m.Ticket(building_id=demo.id, category="cleaning", status=m.TicketStatus.ASSIGNED))
    db.flush()
    tickets = sla.overview(db, demo.id)["tickets"]
    assert count() == small <= 3
    db.rollback()


def test_the_self_refresh_does_not_use_up_a_message_meant_for_the_next_page(client, db, demo):
    from app.dashboard import web

    login(client, CHAIR)
    base = f"/dashboard/{demo.id}"
    flash = web._encode_flash("ok", "ההוצאה אושרה.")
    client.cookies.set(web.FLASH_COOKIE, flash)
    polled = client.get(base, headers={**HTML, home_board.REFRESH_HEADER: "1"})
    assert polled.status_code == 200 and 'class="nd-home"' in polled.text
    assert not any(value.startswith(f"{web.FLASH_COOKIE}=") for value in polled.headers.get_list("set-cookie"))
    assert client.cookies.get(web.FLASH_COOKIE) == flash
    shown = client.get(base, headers=HTML)                         # the page the person really opens shows it once
    assert "ההוצאה אושרה." in shown.text
    assert any(value.startswith(f"{web.FLASH_COOKIE}=") for value in shown.headers.get_list("set-cookie"))


def test_the_page_names_the_approved_expenses_and_keeps_one_readable_text_per_row(client, db, demo):
    login(client, CHAIR)
    page = client.get(f"/dashboard/{demo.id}", headers=HTML).text
    assert "להכנת רשימת תשלומים" in page and "עוד לא נכנסו לרשימת תשלומים" in page
    rows = re.findall(r'<li><a class="rw.*?</a></li>', page, flags=re.S)
    assert rows
    for row in rows:                                               # the flap groups are hidden from a screen reader, one sentence is not
        assert row.count('aria-hidden="true"') == 3 and row.count('class="sr-only"') == 1


def test_identical_rows_become_one_row_with_a_count(db, demo):
    expenses = [m.Expense(id=900 + n, building_id=demo.id, category=category, amount_agorot=10_000 * (n + 1), status=m.ExpenseStatus.PENDING_APPROVAL)
                for n, category in enumerate(("ניקיון", "גינון", "ביטוח"))]
    home = board(db, demo, waiting=dict(QUIET, expenses=expenses, count=3), blocked_reports=[], ladder_errors=[])
    rows = [row for row in home["all_rows"] if row["key"] == "expenses"]
    assert len(rows) == 1                                           # three expenses that wait for approval: one row
    row = rows[0]
    assert row["count"] == 3 and row["text"] == "הוצאות ×3" and row["short"] == "הוצאות ×3"
    assert row["state"] == "לאישור" and row["colour"] == "r" and row["href"].endswith("/expenses")
    assert row["label"].startswith("3 הוצאות מחכות לאישור: ") and all(f"הוצאה {e.id}" in row["label"] for e in expenses)
    assert len(row["text"]) <= home_board.TEXT_W and len(row["short"]) <= home_board.TEXT_W_PHONE
    # one expense alone keeps its own words, and rows that lead to different pages are never merged
    home = board(db, demo, waiting=dict(QUIET, expenses=expenses[:1], count=1), blocked_reports=[], ladder_errors=[],
                 tickets={"open": 2, "overdue": 0, "tickets": [ticket_row(701), ticket_row(702)]})
    assert next(r for r in home["all_rows"] if r["key"] == "expenses")["text"] == "הוצאה ניקיון"
    assert len([r for r in home["all_rows"] if r["key"] == "calls"]) == 2
    assert all(r["count"] == 1 for r in home["all_rows"])
    # the count always fits the board, also with a long word and a large number, on a phone too
    many = [m.PaymentBatch(id=n, building_id=demo.id, total_agorot=1000) for n in range(1, 13)]
    row = next(r for r in board(db, demo, waiting=dict(QUIET, batches=many, count=12))["all_rows"] if r["state"] == "לביצוע")
    assert row["count"] == 12 and row["text"].endswith(" ×12") and row["short"] == "רשימות ×12"
    assert len(row["text"]) <= home_board.TEXT_W and "ועוד 9" in row["label"]


def test_a_blocked_debt_ladder_step_is_a_red_row_that_leads_to_the_debtors(db, demo):
    errors = alerts.ladder_errors(db, building_id=demo.id)
    assert errors, "the seed has a blocked debt-ladder step"
    home = board(db, demo)
    rows = [row for row in home["all_rows"] if row["state"] == "נחסם"]
    assert len(rows) == 1
    row = rows[0]
    assert row["colour"] == "r" and row["key"] == "debt" and row["href"] == f"/dashboard/{demo.id}/debtors"
    assert row["text"] == "טיפול בחייבים" and row["count"] == len(errors)
    assert "שלב בטיפול בחייבים לא בוצע" in row["label"] and errors[0]["hint"].rstrip(".") in row["label"]
    if errors[0]["unit"]:
        assert f"דירה {errors[0]['unit'].number}" in row["label"]
    # two blocked steps: one row with a count; none: no row, and the key is not red because of it
    two = board(db, demo, ladder_errors=errors[:1] * 2)
    row = next(r for r in two["all_rows"] if r["state"] == "נחסם")
    assert row["count"] == 2 and row["text"] == "טיפול בחייבים ×2" and row["short"] == "חייבים ×2"
    assert not any(r["state"] == "נחסם" for r in board(db, demo, ladder_errors=[])["all_rows"])


def test_a_phone_gets_a_status_word_that_fits_its_narrow_column(db, demo):
    rows = [ticket_row(800 + n, status=status.value) for n, status in enumerate(m.TicketStatus)]
    home = board(db, demo, tickets={"open": len(rows), "overdue": 0, "tickets": rows})
    for row in home["all_rows"]:
        assert row["state_short"] and len(row["state_short"]) <= home_board.STATE_W_PHONE, row
        assert row["state_short"] in row["state"]                  # the same word, or its last word: never another status
    page_row = next(r for r in home["all_rows"] if r["state"] == "אצל מנהל")
    assert page_row["state_short"] == "מנהל"


def test_the_page_has_one_header_and_the_rows_carry_what_a_phone_shows(client, db, demo):
    login(client, CHAIR)
    page = client.get(f"/dashboard/{demo.id}", headers=HTML).text
    assert page.count("<header") == 1                              # the frame's; the scene's heading is not a second one
    assert f'data-board="/dashboard/{demo.id}/board"' in page
    for row in board(db, demo)["rows"]:
        assert f'data-xs="{row["short"]}" data-s="{row["state"]}" data-ss="{row["state_short"]}" data-n="{row["count"]}"' in page
