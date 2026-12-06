"""The home screen (new design): the board rows and the keys come from real records only."""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from app.billing import bank_import, common, ledger
from app.core import models as m
from app.core.timeutil import local_today, period_of, utcnow
from app.dashboard import alerts, home_board
from app.dashboard.routes_committee import waiting_for_committee
from app.dispatch import sla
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
    assert sum(1 for row in home["all_rows"] if row["key"] == "expenses") == len(waiting["expenses"]) >= 1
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
    assert keys["batches"]["level"] == "" and keys["export"]["level"] == ""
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
