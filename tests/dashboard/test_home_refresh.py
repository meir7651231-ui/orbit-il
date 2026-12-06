"""The home screen's once-a-minute refresh must stay cheap in a large building.

`grow()` and `measure()` are also the measuring tool: run this file with `-s` to see the number
of SQL statements and the time of one refresh on a 200-unit building."""
from __future__ import annotations

import re
import time
from datetime import time as clock
from datetime import timedelta

from sqlalchemy import event, select

from app.core import models as m
from app.core.db import get_engine
from app.core.timeutil import local_to_utc, local_today, period_of
from app.dashboard import home_board
from tests.dashboard.conftest import HTML, login

CHAIR = "0501234567"
UNITS = 200


def grow(db, building, units: int = UNITS, months: int = 3) -> None:
    """Make the demo building a `units`-unit building: every added unit is charged for the last
    `months` months and paid them (one unit in nine did not pay the current month)."""
    have = len(list(db.scalars(select(m.Unit.id).where(m.Unit.building_id == building.id))))
    today = local_today()
    firsts, first = [], today.replace(day=1)
    for _ in range(months):
        firsts.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    for number in range(have + 1, units + 1):
        unit = m.Unit(building_id=building.id, number=str(number), floor=(number - 1) // 8 + 1, area_sqm=80.0,
                      monthly_fee_agorot=35_000)
        db.add(unit)
        db.flush()
        for index, month in enumerate(firsts):
            charge = m.Charge(building_id=building.id, unit_id=unit.id, period=period_of(month), type=m.ChargeType.MONTHLY,
                              amount_agorot=35_000, due_date=month + timedelta(days=9), description="תשלום חודשי")
            db.add(charge)
            db.flush()
            if index == 0 and number % 9 == 0:
                continue
            payment = m.Payment(building_id=building.id, unit_id=unit.id, amount_agorot=35_000, method=m.PaymentMethod.CARD,
                                source=m.PaymentSource.WEBHOOK, provider_payment_id=f"grow_{number}_{index}",
                                received_at=local_to_utc(month, clock(3, 0)))
            db.add(payment)
            db.flush()
            db.add(m.PaymentAllocation(payment_id=payment.id, charge_id=charge.id, amount_agorot=35_000))
            charge.status = m.ChargeStatus.PAID
    building.units_count = units
    db.commit()


def measure(call) -> tuple[int, float, object]:
    """(SQL statements, seconds, result) of one call."""
    seen: list[str] = []

    def note(conn, cursor, statement, *rest):
        seen.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", note)
    started = time.perf_counter()
    try:
        result = call()
    finally:
        event.remove(engine, "before_cursor_execute", note)
    return len(seen), time.perf_counter() - started, result


REFRESH = {**HTML, home_board.REFRESH_HEADER: "1"}
CEILING = 12            # SQL statements of a refresh when nothing changed: the sign-in checks and one fingerprint


def test_a_refresh_of_a_200_unit_building_that_did_not_change_is_a_few_statements(client, db, demo):
    home_board.cache_clear()
    grow(db, demo)
    login(client, CHAIR)
    base = f"/dashboard/{demo.id}"
    page_q, page_s, page = measure(lambda: client.get(base, headers=REFRESH))          # what a refresh used to be: the whole page
    first_q, first_s, first = measure(lambda: client.get(base + "/board", headers=REFRESH))
    assert first.status_code == 200 and first.headers["etag"] and 'class="nd-home"' in first.text
    kept = [measure(lambda: client.get(base + "/board", headers=REFRESH)) for _ in range(5)]
    same = [measure(lambda: client.get(base + "/board", headers={**REFRESH, "If-None-Match": first.headers["etag"]})) for _ in range(5)]
    for queries, _, response in kept:
        assert response.status_code == 200 and response.text == first.text
        assert queries <= CEILING, f"a refresh with no change ran {queries} SQL statements"
    for queries, _, response in same:
        assert response.status_code == 304 and not response.content and queries <= CEILING
    assert page_q > 20 * CEILING                                    # the ceiling is far below what building the board costs

    def ms(seconds: float) -> str:
        return f"{seconds * 1000:.0f} ms"

    print(f"\n{UNITS} units. whole page (the refresh before): {page_q} statements, {ms(page_s)}, {len(page.content)} bytes"
          f"\n  /board, first (builds and keeps): {first_q} statements, {ms(first_s)}, {len(first.content)} bytes"
          f"\n  /board, nothing changed: {kept[0][0]} statements, {ms(min(k[1] for k in kept))}..{ms(max(k[1] for k in kept))}"
          f"\n  /board, nothing changed, If-None-Match: {same[0][0]} statements, {ms(min(k[1] for k in same))}..{ms(max(k[1] for k in same))}, 0 bytes")


def test_the_kept_board_is_dropped_as_soon_as_something_it_shows_changes(client, db, demo):
    home_board.cache_clear()
    login(client, CHAIR)
    base = f"/dashboard/{demo.id}"
    first = client.get(base + "/board", headers=REFRESH)
    assert client.get(base + "/board", headers={**REFRESH, "If-None-Match": first.headers["etag"]}).status_code == 304
    # a new record: an expense that waits for approval
    db.rollback()                                                   # see what the sign-in wrote before writing
    db.add(m.Expense(building_id=demo.id, category="בדיקת רענון", amount_agorot=12_300, status=m.ExpenseStatus.PENDING_APPROVAL))
    db.commit()
    second = client.get(base + "/board", headers={**REFRESH, "If-None-Match": first.headers["etag"]})
    assert second.status_code == 200 and second.headers["etag"] != first.headers["etag"]
    assert "הוצאות ×2" in second.text and "בדיקת רענון" in second.text and "הוצאות ×2" not in first.text
    # a change of an existing record (no new row): the expense is approved by someone
    expense = db.scalar(select(m.Expense).where(m.Expense.category == "בדיקת רענון"))
    expense.status = m.ExpenseStatus.PAID
    db.commit()
    third = client.get(base + "/board", headers={**REFRESH, "If-None-Match": second.headers["etag"]})
    assert third.status_code == 200 and "הוצאות ×2" not in third.text
    # a removed record
    before = home_board.fingerprint(db, demo.id)
    db.delete(expense)
    db.commit()
    assert home_board.fingerprint(db, demo.id) != before


def test_a_kept_board_expires_by_itself_and_is_kept_per_building_and_per_kind_of_viewer(db, demo):
    home_board.cache_clear()
    made: list[str] = []

    def make() -> str:
        made.append("x")
        return f"<div>{len(made)}</div>"

    html, etag, kept = home_board.cached(db, demo.id, "", make, now=1000.0)
    assert (html, kept) == ("<div>1</div>", False) and etag.startswith('"')
    assert home_board.cached(db, demo.id, "", make, now=1000.0 + home_board.CACHE_SECONDS - 1) == (html, etag, True)
    assert home_board.cached(db, demo.id, "", make, now=1000.0 + home_board.CACHE_SECONDS + 1)[2] is False     # what the clock alone changes
    assert home_board.cached(db, demo.id, "אין הרשאת אישור", make, now=1001.0 + home_board.CACHE_SECONDS)[2] is False   # another viewer's text
    assert home_board.cached(db, demo.id + 1, "", make, now=1001.0 + home_board.CACHE_SECONDS)[2] is False
    assert len(made) == 4
    assert home_board.fingerprint(db, demo.id) != home_board.fingerprint(db, demo.id, today=local_today() + timedelta(days=1))


def test_the_board_address_is_the_home_screen_without_the_frame_and_keeps_the_same_doors_closed(client, db, demo):
    home_board.cache_clear()
    login(client, CHAIR)
    base = f"/dashboard/{demo.id}"
    flash_free = client.get(base + "/board", headers=REFRESH)
    assert flash_free.status_code == 200 and "set-cookie" not in flash_free.headers
    assert flash_free.headers["cache-control"] == "private, no-store"
    text = flash_free.text
    assert text.lstrip().startswith("<div class=\"nd-home\"") and "<html" not in text and "<main" not in text and "data-b3d" not in text
    assert "<style" not in text and " style=" not in text and "csrf" not in text.lower()
    page = client.get(base, headers=HTML).text
    for marker in ('data-rows', 'data-stat="waiting"', 'data-live="notes"', 'data-more', 'data-card="debt"', 'data-key="bank"'):
        assert marker in text and marker in page                    # everything the script moves is in both
    assert re.findall(r'data-label="[^"]*"', text) == re.findall(r'data-label="[^"]*"', page)
    login(client, "0501234517")                                     # an owner who is not on the committee
    assert client.get(base + "/board", headers=REFRESH).status_code == 403
    client.cookies.clear()
    assert client.get(base + "/board", headers=REFRESH, follow_redirects=False).status_code in (303, 401, 403)
