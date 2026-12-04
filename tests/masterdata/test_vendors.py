"""Item 5: vendors are added, edited and deactivated; trades, Shabbat availability and the
emergency on-call order per trade are set from the screens."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select

from app.core import models as m
from app.core.timeutil import local_to_utc
from app.dispatch import emergency, tickets, vendor_quality
from tests.conftest import fresh
from tests.masterdata.conftest import audit_rows, err, get, ok, post

VENDOR = {"name": "אינסטלציה מהירה", "trade": "plumbing", "phone": "052-8001001", "license_number": "12345",
          "license_expiry": "2031-01-01", "insurance_expiry": "2031-06-30", "night_callout": "450"}


def vendor_named(db, name: str) -> m.Vendor:
    return db.scalar(select(m.Vendor).where(m.Vendor.name == name))


def make_vendor(client, db, world, name: str, phone: str, trade: str = "plumbing", **extra) -> m.Vendor:
    ok(post(client, world["admin"], "/admin/vendors/new", {**VENDOR, "name": name, "phone": phone, "trade": trade, **extra}))
    fresh(db)
    return vendor_named(db, name)


def test_admin_creates_edits_and_deactivates_a_vendor(client, db, world):
    assert "ספק חדש" in get(client, world["admin"], "/admin/vendors/new").text
    response = post(client, world["admin"], "/admin/vendors/new", VENDOR)
    assert "הספק נוסף" in ok(response)
    fresh(db)
    vendor = vendor_named(db, "אינסטלציה מהירה")
    assert response.headers["location"] == f"/admin/vendors/{vendor.id}"
    assert (vendor.trade, vendor.phone_e164, vendor.night_callout_agorot, vendor.active) == (m.Trade.PLUMBING, "+972528001001", 45_000, True)
    assert vendor.available_shabbat_holidays is False and vendor.insurance_expiry.isoformat() == "2031-06-30"
    created = audit_rows(db, "vendor_created", entity_id=vendor.id)
    assert len(created) == 1 and created[0].actor == f"person:{world['admin'].person_id}" and created[0].after_json["trade"] == "plumbing"
    assert "אינסטלציה מהירה" in get(client, world["admin"], "/admin/vendors").text

    # Shabbat and holidays: the field that decides whether the vendor is called on a rest day
    saturday = local_to_utc(datetime(2027, 1, 16, 10, 0).date(), datetime(2027, 1, 16, 10, 0).time())
    assert vendor_quality.is_available_now(vendor, saturday) is False
    ok(post(client, world["admin"], f"/admin/vendors/{vendor.id}", {**VENDOR, "trade": "electric", "available_shabbat_holidays": "1",
                                                                   "insurance_expiry": "2032-01-01"}))
    fresh(db)
    vendor = db.get(m.Vendor, vendor.id)
    assert vendor.available_shabbat_holidays is True and vendor.trade == m.Trade.ELECTRIC
    assert vendor_quality.is_available_now(vendor, saturday) is True
    updated = audit_rows(db, "vendor_updated", entity_id=vendor.id)[0]
    assert updated.before_json == {"trade": "plumbing", "insurance_expiry": "2031-06-30", "available_shabbat_holidays": False}
    assert updated.after_json == {"trade": "electric", "insurance_expiry": "2032-01-01", "available_shabbat_holidays": True}

    # deactivate: not eligible for work any more; the message names the buildings to fix
    db.add(m.BuildingVendor(building_id=world["a"].id, vendor_id=vendor.id, trade=m.Trade.ELECTRIC, is_on_call=True, on_call_priority=1))
    db.commit()
    message = ok(post(client, world["admin"], f"/admin/vendors/{vendor.id}/active", {"active": "0"}))
    assert "הושבת" in message and world["a"].name in message
    fresh(db)
    vendor = db.get(m.Vendor, vendor.id)
    assert vendor.active is False and vendor_quality.is_eligible(vendor) is False
    assert audit_rows(db, "vendor_deactivated", entity_id=vendor.id)
    assert "כבר במצב הזה" in err(post(client, world["admin"], f"/admin/vendors/{vendor.id}/active", {"active": "0"}))
    ok(post(client, world["admin"], f"/admin/vendors/{vendor.id}/active", {"active": "1"}))
    fresh(db)
    assert db.get(m.Vendor, vendor.id).active is True and audit_rows(db, "vendor_activated", entity_id=vendor.id)


def test_vendor_form_refuses_bad_input_and_a_second_active_vendor_with_the_same_phone(client, db, world):
    make_vendor(client, db, world, "ספק ראשון", "052-8001001")
    cases = [({"name": ""}, "חובה למלא: שם הספק"), ({"phone": ""}, "חובה למלא: טלפון הספק"), ({"phone": "1234"}, "אינו תקין"),
             ({"trade": "magic"}, "תחום"), ({"night_callout": "-100"}, "אינו יכול להיות שלילי"), ({"license_expiry": "מחר"}, "התאריך אינו תקין"),
             ({"phone": "0528001001"}, "כבר קיים ספק פעיל עם המספר הזה: ספק ראשון")]
    for change, expected in cases:
        response = post(client, world["admin"], "/admin/vendors/new", {**VENDOR, "name": "ספק שני", "phone": "052-8001002", **change})
        assert response.status_code == 422 and expected in response.text, change
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Vendor)) == 1
    for user in (world["chair"], world["committee_b"], world["owner"]):
        assert get(client, user, "/admin/vendors/new").status_code == 403
        assert post(client, user, "/admin/vendors/new", VENDOR).status_code == 403
        assert post(client, user, "/admin/vendors/1", VENDOR).status_code == 403
        assert post(client, user, "/admin/vendors/1/active", {"active": "0"}).status_code == 403
    assert get(client, world["admin"], "/admin/vendors/999").status_code == 404
    fresh(db)
    assert db.get(m.Vendor, 1).active is True and db.get(m.Vendor, 1).name == "ספק ראשון"


def test_on_call_order_per_trade_is_what_the_emergency_dispatch_uses(client, db, world):
    a = world["a"]
    first = make_vendor(client, db, world, "שרברב א", "052-8001001")
    second = make_vendor(client, db, world, "שרברב ב", "052-8001002")
    third = make_vendor(client, db, world, "שרברב ג", "052-8001003")
    electrician = make_vendor(client, db, world, "חשמלאי", "052-8001004", trade="electric")
    path = f"/admin/buildings/{a.id}/vendors"
    assert "חסרים כוננים" in get(client, world["admin"], path).text
    ok(post(client, world["admin"], path, {"vendor_id": str(first.id), "is_on_call": "1", "is_default": "1", "contract_monthly": "1200",
                                           "contract_end_date": "2030-12-31"}))
    ok(post(client, world["admin"], path, {"vendor_id": str(second.id), "is_on_call": "1"}))
    ok(post(client, world["admin"], path, {"vendor_id": str(third.id), "is_on_call": "1", "is_default": "1"}))
    ok(post(client, world["admin"], path, {"vendor_id": str(electrician.id), "is_on_call": "1"}))
    fresh(db)

    def links() -> dict[int, m.BuildingVendor]:
        fresh(db)
        return {link.vendor_id: link for link in db.scalars(select(m.BuildingVendor).where(m.BuildingVendor.building_id == a.id))}

    def order() -> list[str]:
        fresh(db)
        ticket = tickets.create(db, a.id, category="plumbing", description="הצפה", urgency="emergency")
        names = [v.name for v in emergency.on_call_vendors(db, ticket, "plumbing", local_to_utc(datetime(2027, 1, 12).date(),
                                                                                                datetime(2027, 1, 12, 11, 0).time()))]
        db.rollback()
        return names

    state = links()
    assert [state[v.id].on_call_priority for v in (first, second, third)] == [1, 2, 3] and state[electrician.id].on_call_priority == 1
    assert state[first.id].is_default is False and state[third.id].is_default is True          # one default vendor per trade
    assert state[first.id].contract_monthly_agorot == 120_000 and state[first.id].trade == m.Trade.PLUMBING
    assert order() == ["שרברב א", "שרברב ב", "שרברב ג"]
    # the third vendor moves to the head of the queue; the others close ranks
    ok(post(client, world["admin"], f"{path}/{state[third.id].id}", {"trade": "plumbing", "is_on_call": "1", "on_call_priority": "1"}))
    state = links()
    assert [state[v.id].on_call_priority for v in (third, first, second)] == [1, 2, 3] and order() == ["שרברב ג", "שרברב א", "שרברב ב"]
    assert state[electrician.id].on_call_priority == 1                          # another trade is not touched
    # taken off call, and a link removed: the numbering has no holes
    ok(post(client, world["admin"], f"{path}/{state[first.id].id}", {"trade": "plumbing", "contract_monthly": "1200"}))
    state = links()
    assert state[first.id].is_on_call is False and state[first.id].on_call_priority is None
    assert [state[v.id].on_call_priority for v in (third, second)] == [1, 2] and order() == ["שרברב ג", "שרברב ב"]
    ok(post(client, world["admin"], f"{path}/{state[third.id].id}/remove"))
    state = links()
    assert third.id not in state and state[second.id].on_call_priority == 1 and order() == ["שרברב ב"]
    # a deactivated vendor is skipped by the dispatch even though the link is still there
    ok(post(client, world["admin"], f"/admin/vendors/{second.id}/active", {"active": "0"}))
    assert order() == []
    page = get(client, world["admin"], path).text
    assert "לא פעיל" in page and "חסרים כוננים" in page

    actions = {row.action for row in db.scalars(select(m.AuditLog).where(m.AuditLog.entity == "building_vendors", m.AuditLog.building_id == a.id))}
    assert actions == {"building_vendor_added", "building_vendor_updated", "building_vendor_removed"}
    moved = audit_rows(db, "building_vendor_updated", building_id=a.id)[0]
    assert moved.before_json == {"on_call_priority": 3, "is_default": True} and moved.after_json["on_call_priority"] == 1


def test_vendor_links_validation_isolation_and_recurring_tasks(client, db, world):
    a, b = world["a"], world["b"]
    vendor = make_vendor(client, db, world, "גנן", "052-8001001", trade="gardening")
    path = f"/admin/buildings/{a.id}/vendors"
    ok(post(client, world["admin"], path, {"vendor_id": str(vendor.id), "contract_monthly": "800"}))
    ok(post(client, world["admin"], f"/admin/buildings/{b.id}/vendors", {"vendor_id": str(vendor.id)}))
    fresh(db)
    link_a = db.scalar(select(m.BuildingVendor).where(m.BuildingVendor.building_id == a.id))
    link_b = db.scalar(select(m.BuildingVendor).where(m.BuildingVendor.building_id == b.id))
    for form, expected in (({"vendor_id": str(vendor.id)}, "כבר משויך לבניין בתחום הזה"), ({"vendor_id": "999"}, "יש לבחור ספק"),
                           ({"vendor_id": str(vendor.id), "trade": "cleaning", "contract_monthly": "-5"}, "אינו יכול להיות שלילי"),
                           ({"vendor_id": str(vendor.id), "trade": "cleaning", "contract_end_date": "2030-01-01"}, "יש למלא גם את התשלום החודשי"),
                           ({"vendor_id": str(vendor.id), "trade": "cleaning", "is_on_call": "1", "on_call_priority": "0"}, "בין 1 ל-20")):
        assert expected in err(post(client, world["admin"], path, form)), form
    # the link of building B is not reachable through building A
    assert post(client, world["admin"], f"{path}/{link_b.id}", {"is_on_call": "1"}).status_code == 404
    assert post(client, world["admin"], f"{path}/{link_b.id}/remove").status_code == 404
    for user in (world["chair"], world["member"], world["committee_b"], world["owner"]):
        assert get(client, user, path).status_code == 403
        assert post(client, user, path, {"vendor_id": str(vendor.id), "trade": "cleaning"}).status_code == 403
        assert post(client, user, f"{path}/{link_a.id}", {"is_on_call": "1"}).status_code == 403
        assert post(client, user, f"{path}/{link_a.id}/remove").status_code == 403
    # the committee still sees its vendors on the read-only screen
    assert "גנן" in get(client, world["chair"], f"/dashboard/{a.id}/vendors").text
    # removing the link leaves a recurring task without a fixed vendor, and says so
    db.add(m.RecurringTask(building_id=a.id, title="גינון", trade=m.Trade.GARDENING, vendor_id=vendor.id, rrule="FREQ=WEEKLY"))
    db.commit()
    assert "משימות תקופתיות נשארו בלי ספק קבוע" in ok(post(client, world["admin"], f"{path}/{link_a.id}/remove"))
    fresh(db)
    assert db.scalar(select(m.RecurringTask.vendor_id).where(m.RecurringTask.building_id == a.id)) is None
    assert db.get(m.BuildingVendor, link_b.id) is not None                      # building B keeps its link
    # an inactive vendor cannot be linked
    ok(post(client, world["admin"], f"/admin/vendors/{vendor.id}/active", {"active": "0"}))
    assert "אינו פעיל" in err(post(client, world["admin"], path, {"vendor_id": str(vendor.id)}))
