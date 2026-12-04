"""Things every new screen shares: Hebrew RTL pages, the CSRF field in every form (checked
through a real cookie login), the HTML page for a malformed form (item 8), paging of the long
lists (item 8), no route left open to another building, and migration 0006 up and down."""
from __future__ import annotations

import re

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text

from app.billing import charges, expenses
from app.core import db as core_db
from app.core import models as m
from app.core.config import reset_settings_cache
from app.core.routing import list_routes
from app.core.timeutil import local_today, period_of
from tests.conftest import REPO, auth_headers, fresh
from tests.dashboard.conftest import HTML, login
from tests.dashboard.conftest import post as cookie_post
from tests.masterdata.conftest import get, post, units_of

FORM = re.compile(r"<form[^>]*method=\"post\".*?</form>", re.S)


def local(db, user: m.User) -> str:
    return "0" + db.get(m.Person, user.person_id).phone_e164[4:]


def new_routes(app) -> list[tuple[str, str]]:
    return [(method, path) for path, methods in list_routes(app) for method in sorted(methods - {"HEAD", "OPTIONS"})
            if "/setup" in path or path.startswith("/admin/buildings/{building_id}") or path.startswith("/admin/vendors/")
            or path == "/admin/buildings/new"]


def test_every_new_screen_is_hebrew_rtl_and_every_form_carries_the_csrf_field(client, db, world):
    a = world["a"]
    vendor = m.Vendor(name="ספק", trade=m.Trade.CLEANING, phone_e164="+972528000001")
    db.add(vendor)
    db.flush()
    db.add(m.BuildingVendor(building_id=a.id, vendor_id=vendor.id, trade=m.Trade.CLEANING))
    db.add(m.RecurringTask(building_id=a.id, title="ניקיון", trade=m.Trade.CLEANING, rrule="FREQ=WEEKLY", next_due=local_today()))
    db.commit()
    unit = units_of(db, a)[0]
    person_id = db.scalar(select(m.UnitPerson.person_id).where(m.UnitPerson.unit_id == unit.id))
    committee_pages = [f"/dashboard/{a.id}/setup", f"/dashboard/{a.id}/setup/units", f"/dashboard/{a.id}/setup/units/{unit.id}",
                       f"/dashboard/{a.id}/setup/people", f"/dashboard/{a.id}/setup/people/{person_id}", f"/dashboard/{a.id}/setup/tasks"]
    admin_pages = committee_pages + ["/admin/buildings/new", f"/admin/buildings/{a.id}", f"/admin/buildings/{a.id}/committee",
                                     f"/admin/buildings/{a.id}/vendors", f"/admin/buildings/{a.id}/activate",
                                     f"/admin/buildings/{a.id}/offboarding", "/admin/vendors/new", f"/admin/vendors/{vendor.id}"]
    forms = 0
    for user, pages in ((world["chair"], committee_pages), (world["admin"], admin_pages)):
        login(client, local(db, user))
        for path in pages:
            page = client.get(path, headers=HTML)
            assert page.status_code == 200, path
            assert '<html lang="he" dir="rtl">' in page.text and "<h1" in page.text, path
            assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in page.text, path
            assert not re.findall(r'(?:src|href|action)="(?!/|#)[^"]*"', page.text), f"{path}: a link outside the application"
            assert "style=" not in page.text and "<script>" not in page.text, f"{path}: inline style or script (the CSP forbids both)"
            for form in FORM.findall(page.text):
                assert 'name="csrf_token"' in form, f"{path}: a POST form without the CSRF field"
                forms += 1
            for control in re.findall(r"<(?:input|select|textarea)\b[^>]*>", page.text):
                if 'type="hidden"' in control or "nav-toggle" in control:
                    continue
                ident = re.search(r'\bid="([^"]+)"', control)
                assert ident and f'for="{ident.group(1)}"' in page.text, f"{path}: a control without a label: {control}"
    assert forms >= 30
    # the menu of the building leads to the hub, and the hub does not send a committee member to admin screens
    login(client, local(db, world["chair"]))
    assert f'href="/dashboard/{a.id}/setup"' in client.get(f"/dashboard/{a.id}", headers=HTML).text
    hub = client.get(f"/dashboard/{a.id}/setup", headers=HTML).text
    assert "/admin/" not in hub and "פעולות של מנהל החברה" not in hub
    # a cookie session without the CSRF token is refused; with it the form works
    refused = client.post(f"/dashboard/{a.id}/setup/units/{unit.id}", data={"floor": "5"}, headers=HTML, follow_redirects=False)
    assert refused.status_code == 403 and "הטופס פג תוקף" in refused.text
    done = cookie_post(client, f"/dashboard/{a.id}/setup/units/{unit.id}", {"floor": "5"}, token_from=f"/dashboard/{a.id}/setup/units/{unit.id}")
    assert done.status_code == 303
    fresh(db)
    assert db.get(m.Unit, unit.id).floor == 5


def test_no_new_route_is_open_to_another_building_to_an_owner_or_to_a_stranger(client, db, world):
    a, b = world["a"], world["b"]
    routes = new_routes(client.app)
    assert len(routes) >= 40
    fill = lambda path, building_id: re.sub(r"\{([a-z_]+)\}", lambda mm: str(building_id) if mm.group(1) == "building_id" else "1", path)  # noqa: E731
    for method, path in routes:
        for user in (world["committee_b"], world["owner"]):
            status = client.request(method, fill(path, a.id), headers={**auth_headers(user), **HTML}).status_code
            assert status == 403, f"{method} {path}: {status} for user {user.id}"
        assert client.request(method, fill(path, a.id), headers=HTML).status_code == 401, (method, path)
        if path.startswith("/admin"):                    # the own committee too: these are the owner's screens
            for user in (world["chair"], world["member"]):
                assert client.request(method, fill(path, a.id), headers={**auth_headers(user), **HTML}).status_code == 403, (method, path)
        else:                                            # A's committee on building B
            assert client.request(method, fill(path, b.id), headers={**auth_headers(world["chair"]), **HTML}).status_code == 403, (method, path)


def test_malformed_form_gets_a_hebrew_page_and_the_json_api_keeps_its_json(client, db, world):
    a = world["a"]
    path = f"/dashboard/{a.id}/billing/payments"
    page = post(client, world["chair"], path, {"unit_id": "לא מספר", "amount": "100", "method": "cheque"})
    assert page.status_code == 422 and '<html lang="he" dir="rtl">' in page.text
    assert "אחד השדות בטופס חסר או שאינו תקין" in page.text and "דבר לא נשמר" in page.text and "detail" not in page.text
    missing = post(client, world["chair"], path, {})
    assert missing.status_code == 422 and "הבקשה לא התקבלה" in missing.text
    paged = get(client, world["chair"], f"/dashboard/{a.id}/setup/units?page=abc")
    assert paged.status_code == 422 and "אחד השדות" in paged.text
    # a caller that does not ask for HTML still gets FastAPI's JSON, on the screens and on the API
    raw = client.post(path, data={"unit_id": "x"}, headers=auth_headers(world["chair"]))
    assert raw.status_code == 422 and raw.json()["detail"][0]["loc"][-1] in ("unit_id", "amount", "method")
    api = client.post("/auth/request-code", json={}, headers=HTML)
    assert api.status_code == 422 and "detail" in api.json()
    fresh(db)
    assert db.scalar(select(m.Payment.id).limit(1)) is None


def test_long_billing_and_expense_lists_are_paged(client, db, world):
    a = world["a"]
    for number in range(10, 60):
        db.add(m.Unit(building_id=a.id, number=str(number), monthly_fee_agorot=10_000))
    db.flush()
    period = period_of(local_today())
    assert len(charges.create_monthly_charges(db, a.id, period)) == 53
    for index in range(45):
        expenses.record_expense(db, building_id=a.id, category=f"הוצאה {index:02d}", amount_agorot=1_000 + index, invoice_number=str(index))
    db.commit()
    billing = get(client, world["chair"], f"/dashboard/{a.id}/billing").text
    assert "1 עד 40 מתוך 53 חיובים" in billing and "cpage=2" in billing and billing.count("ביטול חיוב</summary>") == 40
    second = get(client, world["chair"], f"/dashboard/{a.id}/billing?period={period}&cpage=2").text
    assert "41 עד 53 מתוך 53 חיובים" in second and second.count("ביטול חיוב</summary>") == 13 and "דירה 59" in second
    listing = get(client, world["chair"], f"/dashboard/{a.id}/expenses").text
    assert "1 עד 40 מתוך 45 הוצאות" in listing and "expenses?page=2" in listing
    # what waits for approval is on the first page, whatever its number
    assert listing.count("אישור ההוצאה</button>") == 40
    rest = get(client, world["chair"], f"/dashboard/{a.id}/expenses?page=2").text
    assert "41 עד 45 מתוך 45" in rest and rest.count("אישור ההוצאה</button>") == 5
    # a short list shows no pager
    assert 'class="pager"' not in get(client, world["chair"], f"/dashboard/{world['a'].id}/payment-batches").text
    assert 'class="pager"' not in get(client, world["committee_b"], f"/dashboard/{world['b'].id}/expenses").text


def test_migration_0006_upgrades_and_downgrades(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migrate.db'}")
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "app" / "core" / "migrations"))
    config.attributes["connection"] = engine
    config.attributes["configure_logging"] = False
    try:
        command.upgrade(config, "0005")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO buildings (id, name, address, city, units_count, has_elevator, bylaws_type, fee_method, "
                              "instant_limit_agorot, quotes_limit_agorot, emergency_limit_agorot, status, fee_per_unit_agorot, "
                              "min_fee_agorot, created_at, updated_at) VALUES (1, 'x', 'x', 'x', 1, 0, 'standard', 'fixed', 1, 2, 3, "
                              "'active', 1, 1, '2026-01-01', '2026-01-01')"))
            conn.execute(text("INSERT INTO units (id, building_id, number, monthly_fee_agorot, opening_balance_agorot, created_at, updated_at) "
                              "VALUES (1, 1, '1', 35000, 0, '2026-01-01', '2026-01-01')"))
            conn.execute(text("INSERT INTO recurring_tasks (id, building_id, title, rrule, created_at, updated_at) "
                              "VALUES (1, 1, 't', 'FREQ=WEEKLY', '2026-01-01', '2026-01-01')"))
        columns = lambda table: {c["name"] for c in inspect(engine).get_columns(table)}  # noqa: E731
        assert "active" not in columns("units") and "paused" not in columns("recurring_tasks")
        command.upgrade(config, "head")
        assert "active" in columns("units") and "paused" in columns("recurring_tasks")
        with engine.connect() as conn:               # rows that existed before get the safe defaults
            assert conn.execute(text("SELECT active FROM units")).scalar() == 1
            assert conn.execute(text("SELECT paused FROM recurring_tasks")).scalar() == 0
        command.downgrade(config, "0005")
        assert "active" not in columns("units") and "paused" not in columns("recurring_tasks")
        with engine.connect() as conn:               # the data survived the round trip
            assert conn.execute(text("SELECT monthly_fee_agorot FROM units")).scalar() == 35000
            assert conn.execute(text("SELECT title FROM recurring_tasks")).scalar() == "t"
        command.upgrade(config, "head")
        assert "active" in columns("units")
    finally:
        engine.dispose()
        reset_settings_cache()
        core_db.reset_engine()
