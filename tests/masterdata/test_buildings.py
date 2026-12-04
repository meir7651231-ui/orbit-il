"""Item 1 and item 7: the owner creates and edits a building, loads the Excel file, takes the
building live and ends the engagement, all from the screens."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.billing import recurring
from app.core import models as m
from app.core import timeutil
from app.core.config import get_settings
from app.core.timeutil import local_today, period_of
from tests.conftest import fresh
from tests.core.test_importer import workbook_bytes
from tests.masterdata.conftest import add_person, audit_rows, err, get, ok, post, units_of

NEW = {"name": "הזית 3", "address": "הזית 3", "city": "הוד השרון", "gush": "6400", "helka": "17", "has_elevator": "1",
       "bylaws_type": "standard", "fee_method": "fixed", "bank_name": "בנק לדוגמה", "bank_branch": "045", "bank_account": "778899",
       "instant_limit": "500", "quotes_limit": "3000", "emergency_limit": "1500", "fee_per_unit": "39", "min_fee": "590",
       "elevator_rescue": "03-5550101", "main_water_valve_note": "בארון המים בקומת הכניסה"}


def test_admin_creates_a_building_from_the_screen_and_it_is_audited(client, db, world):
    form = get(client, world["admin"], "/admin/buildings/new")
    assert form.status_code == 200 and 'dir="rtl"' in form.text and "בניין חדש" in form.text and 'name="csrf_token"' in form.text
    response = post(client, world["admin"], "/admin/buildings/new", NEW)
    assert "בקליטה" in ok(response)
    fresh(db)
    building = db.scalar(select(m.Building).where(m.Building.name == "הזית 3"))
    assert response.headers["location"] == f"/admin/buildings/{building.id}"
    assert building.status == m.BuildingStatus.ONBOARDING and building.units_count == 0 and building.has_elevator is True
    assert (building.instant_limit_agorot, building.quotes_limit_agorot, building.emergency_limit_agorot) == (50_000, 300_000, 150_000)
    assert (building.fee_per_unit_agorot, building.min_fee_agorot) == (3_900, 59_000)
    assert building.emergency_numbers_json == {"elevator_rescue": "03-5550101"} and building.bank_account == "778899"
    assert building.start_date is None and building.free_until is None            # activation owns these
    actor = f"person:{world['admin'].person_id}"
    created = audit_rows(db, "create", entity="buildings", entity_id=building.id)
    assert len(created) == 1 and created[0].actor == actor and created[0].after_json["address"] == "הזית 3"
    assert audit_rows(db, "building_created", entity_id=building.id)[0].actor == actor
    page = get(client, world["admin"], f"/admin/buildings/{building.id}")
    assert page.status_code == 200 and "קליטת הדירות מקובץ אקסל" in page.text and 'value="הזית 3"' in page.text


def test_building_form_refuses_bad_input_in_hebrew_and_writes_nothing(client, db, world):
    before = db.scalar(select(func.count()).select_from(m.Building))
    cases = [({"name": ""}, "חובה למלא: שם הבניין"), ({"instant_limit": "-5"}, "אינו יכול להיות שלילי"),
             ({"quotes_limit": "abc"}, "הסכום אינו תקין"), ({"instant_limit": "4000"}, "אינה יכולה להיות גבוהה"),
             ({"fee_method": "by_weight"}, "שיטת החיוב"), ({"elevator_rescue": "call me"}, "מספרי החירום"),
             ({"free_until": "2027-13-45"}, "התאריך אינו תקין"), ({"monthly_budget": "0"}, "גדול מאפס")]
    for change, expected in cases:
        response = post(client, world["admin"], "/admin/buildings/new", {**NEW, **change})
        assert response.status_code == 422 and expected in response.text, (change, response.text[-400:])
        assert "הפרטים לא נשמרו" in response.text and 'value="הזית 3"' in response.text or change == {"name": ""}
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Building)) == before


def test_admin_edits_building_details_limits_bank_and_emergency_numbers(client, db, world):
    a = world["a"]
    form = {**NEW, "name": a.name, "address": "אלף 1", "city": "תל אביב", "bank_account": "999000", "instant_limit": "650.50",
            "quotes_limit": "4000", "emergency_limit": "2000", "gas_company": "*6090", "elevator_rescue": "",
            "late_interest_basis": "סעיף 12 לתקנון המוסכם", "free_until": "2027-03-31", "has_elevator": ""}
    assert "פרטי הבניין נשמרו" in ok(post(client, world["admin"], f"/admin/buildings/{a.id}/details", form))
    fresh(db)
    a = db.get(m.Building, a.id)
    assert a.bank_account == "999000" and a.instant_limit_agorot == 65_050 and a.quotes_limit_agorot == 400_000
    assert a.emergency_numbers_json == {"gas_company": "*6090"} and a.has_elevator is False
    assert a.late_interest_basis == "סעיף 12 לתקנון המוסכם" and a.free_until.isoformat() == "2027-03-31"
    assert a.status == m.BuildingStatus.ACTIVE                                   # the form never changes the status
    update = audit_rows(db, "update", entity="buildings", entity_id=a.id)[-1]
    assert update.before_json["bank_account"] == "123" and update.after_json["bank_account"] == "999000"
    assert update.before_json["instant_limit_agorot"] == 50_000 and update.actor == f"person:{world['admin'].person_id}"
    # the bank balance before the first statement line is frozen once the building is live
    post(client, world["admin"], f"/admin/buildings/{a.id}/details", {**form, "opening_bank_balance": "99999"})
    fresh(db)
    assert db.get(m.Building, a.id).opening_bank_balance_agorot is None


def test_switch_to_charging_by_area_needs_an_area_for_every_unit(client, db, world):
    a = world["a"]
    units_of(db, a)[0].area_sqm = None
    db.commit()
    response = post(client, world["admin"], f"/admin/buildings/{a.id}/details", {**NEW, "fee_method": "by_area", "monthly_budget": "1200"})
    assert response.status_code == 422 and "לא רשום שטח" in response.text
    fresh(db)
    assert db.get(m.Building, a.id).fee_method == m.FeeMethod.FIXED


def test_only_the_admin_reaches_the_building_screens(client, db, world):
    a, b = world["a"], world["b"]
    paths = ["/admin/buildings/new", f"/admin/buildings/{a.id}", f"/admin/buildings/{a.id}/activate",
             f"/admin/buildings/{a.id}/offboarding", f"/admin/buildings/{a.id}/committee", f"/admin/buildings/{a.id}/vendors"]
    for user in (world["chair"], world["member"], world["committee_b"], world["owner"]):
        for path in paths:
            assert get(client, user, path).status_code == 403, (user.id, path)
        for path in ("/admin/buildings/new", f"/admin/buildings/{a.id}/details", f"/admin/buildings/{a.id}/activate",
                     f"/admin/buildings/{a.id}/offboarding/notice", f"/admin/buildings/{a.id}/offboarding/close",
                     f"/admin/buildings/{b.id}/details"):
            assert post(client, user, path, {**NEW, "confirm": "1", "next_contact": "מישהו"}).status_code == 403, (user.id, path)
    for path in paths:
        assert post(client, None, path).status_code in (401, 405) and client.get(path).status_code == 401
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Building)) == 2 and db.get(m.Building, a.id).status == m.BuildingStatus.ACTIVE
    assert get(client, world["admin"], "/admin/buildings/9999").status_code == 404


def new_building(client, db, world) -> m.Building:
    post(client, world["admin"], "/admin/buildings/new", NEW)
    fresh(db)
    return db.scalar(select(m.Building).where(m.Building.name == "הזית 3"))


def test_excel_import_from_the_screen_into_a_building_created_by_hand(client, db, world):
    building = new_building(client, db, world)
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    path = f"/admin/buildings/{building.id}/import-file"
    bad = [["1", 1, 80, "דנה לוי", "12", None, None, 350, 0, None]]
    wrong = post(client, world["admin"], path, files={"file": ("b.xlsx", workbook_bytes(units=bad), xlsx)})
    assert wrong.status_code == 422 and "הקובץ לא נקלט" in wrong.text
    fresh(db)
    assert units_of(db, building) == []
    done = post(client, world["admin"], path, files={"file": ("b.xlsx", workbook_bytes(), xlsx)})
    assert "4 דירות" in ok(done) and done.headers["location"] == f"/dashboard/{building.id}/setup/units"
    fresh(db)
    assert [u.number for u in units_of(db, building)] == ["1", "2", "3", "4"] and db.get(m.Building, building.id).units_count == 4
    assert audit_rows(db, "building_imported", entity_id=building.id)
    again = post(client, world["admin"], path, files={"file": ("b.xlsx", workbook_bytes(), xlsx)})
    assert again.status_code == 422 and "כבר רשומות דירות" in again.text
    assert post(client, world["chair"], path, files={"file": ("b.xlsx", workbook_bytes(), xlsx)}).status_code == 403


def onboarding_building(client, db, world) -> m.Building:
    building = new_building(client, db, world)
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    post(client, world["admin"], f"/admin/buildings/{building.id}/import-file", files={"file": ("b.xlsx", workbook_bytes(), xlsx)})
    fresh(db)
    return db.get(m.Building, building.id)


def test_activation_is_blocked_without_an_approver_and_without_the_confirmation(client, db, world):
    building = onboarding_building(client, db, world)
    path = f"/admin/buildings/{building.id}/activate"
    page = get(client, world["admin"], path)
    assert page.status_code == 200 and "אין חבר נציגות שרשאי לאשר" in page.text and "הפעלת הבניין</button>" not in page.text
    assert "תנאי חובה" in err(post(client, world["admin"], path, {"confirm": "1", "start_date": local_today().isoformat()}))
    member = add_person(db, "נציג חדש")
    db.add(m.CommitteeMember(building_id=building.id, person_id=member.id, role=m.CommitteeRole.CHAIR, can_approve=True))
    db.commit()
    assert "תיבת האישור" in err(post(client, world["admin"], path, {"start_date": local_today().isoformat()}))
    assert "יום תחילת השירות" in err(post(client, world["admin"], path, {"confirm": "1", "start_date": "2031-01-01"}))
    fresh(db)
    assert db.get(m.Building, building.id).status == m.BuildingStatus.ONBOARDING
    assert db.scalar(select(func.count()).select_from(m.Charge).where(m.Charge.building_id == building.id)) == 0
    assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.building_id == building.id)) == 0


def test_activation_from_the_screen_uses_the_lifecycle_function(client, db, world):
    building = onboarding_building(client, db, world)
    member = add_person(db, "נציג חדש")
    db.add(m.CommitteeMember(building_id=building.id, person_id=member.id, role=m.CommitteeRole.CHAIR, can_approve=True))
    db.commit()
    path = f"/admin/buildings/{building.id}/activate"
    page = get(client, world["admin"], path)
    assert "מה יקרה בלחיצה" in page.text and "הודעת הפתיחה" in page.text and "אי אפשר לבטל הפעלה" in page.text
    done = post(client, world["admin"], path, {"confirm": "1", "start_date": local_today().isoformat()})
    assert "הבניין פעיל" in ok(done) and done.headers["location"] == f"/dashboard/{building.id}"
    fresh(db)
    building = db.get(m.Building, building.id)
    assert building.status == m.BuildingStatus.ACTIVE and building.start_date == local_today() and building.free_until is not None
    monthly = db.scalars(select(m.Charge).where(m.Charge.building_id == building.id, m.Charge.type == m.ChargeType.MONTHLY)).all()
    assert len(monthly) == 4 and {c.period for c in monthly} == {period_of(local_today())}
    opening = db.scalars(select(m.Charge).where(m.Charge.building_id == building.id, m.Charge.type == m.ChargeType.OPENING_BALANCE)).all()
    assert [c.amount_agorot for c in opening] == [70_050]
    welcome = [row for row in db.scalars(select(m.Outbox).where(m.Outbox.building_id == building.id))
               if row.payload_json.get("template") == "resident_welcome"]
    assert len(welcome) == 5                                                   # 3 owners, 1 tenant, the committee member
    activated = audit_rows(db, "building_activated", entity_id=building.id)
    assert len(activated) == 1 and activated[0].actor == f"person:{world['admin'].person_id}"
    # a second press changes nothing
    assert "בקליטה" in err(post(client, world["admin"], path, {"confirm": "1", "start_date": local_today().isoformat()}))
    assert "אין מה להפעיל" in get(client, world["admin"], path).text


def test_offboarding_screen_shows_what_will_happen_and_needs_an_explicit_confirmation(client, db, world):
    a = world["a"]
    unit = units_of(db, a)[0]
    recurring.register_mandate(db, unit.id, None, "mocktok_abc")
    db.commit()
    path = f"/admin/buildings/{a.id}/offboarding"
    page = get(client, world["admin"], path).text
    days = get_settings().OFFBOARDING_NOTICE_DAYS
    for text in ("הודעת סיום", f"{days} ימי הודעה מוקדמת", "חבילת המסירה", "חיוב קבוע אחד פעיל", "מותממים", "הרשומות הכספיות",
                 "אין במערכת ביטול להודעת סיום", 'name="confirm"', "יושבת ראש א"):
        assert text in page, text
    # without the checkbox, and without a contact: nothing happens
    assert "תיבת האישור" in err(post(client, world["admin"], path + "/notice", {"next_contact": "ועד הבית"}))
    assert "חובה למלא" in err(post(client, world["admin"], path + "/notice", {"confirm": "1", "next_contact": " "}))
    assert "יום השירות האחרון" in err(post(client, world["admin"], path + "/close", {"confirm": "1"}))
    fresh(db)
    assert db.get(m.Building, a.id).status == m.BuildingStatus.ACTIVE
    assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.building_id == a.id)) == 0

    assert "הודעת הסיום נרשמה" in ok(post(client, world["admin"], path + "/notice", {"confirm": "1", "next_contact": "רותי מהנציגות 050-7654321"}))
    fresh(db)
    a = db.get(m.Building, a.id)
    assert a.status == m.BuildingStatus.OFFBOARDING and a.end_date == local_today() + timedelta(days=days)
    messages = [row for row in db.scalars(select(m.Outbox).where(m.Outbox.building_id == a.id))
                if row.payload_json.get("template") == "service_termination"]
    assert len(messages) == 6 and all("רותי מהנציגות" in row.payload_json["params"]["text"] for row in messages)   # 4 owners, 2 committee
    notice = audit_rows(db, "offboarding_notice", entity_id=a.id)
    assert len(notice) == 1 and notice[0].actor == f"person:{world['admin'].person_id}"
    assert recurring.active_mandate(db, unit.id) is not None                  # service goes on until the end date
    # a second notice, and closing before the end date, are refused
    assert "דבר לא בוצע" in err(post(client, world["admin"], path + "/notice", {"confirm": "1", "next_contact": "מישהו"}))
    assert "כבר הגיע" in err(post(client, world["admin"], path + "/close", {"confirm": "1"}))
    assert "ייסגר לבד ביום השירות האחרון" in get(client, world["admin"], path).text

    with timeutil.frozen_time(datetime.combine(a.end_date + timedelta(days=1), datetime.min.time()).replace(hour=10)):
        token_user = world["admin"]
        assert "סגירת הבניין עכשיו" in get(client, token_user, path).text
        assert "תיבת האישור" in err(post(client, token_user, path + "/close", {}))
        assert "הבניין נסגר" in ok(post(client, token_user, path + "/close", {"confirm": "1"}))
        fresh(db)
        a = db.get(m.Building, a.id)
        assert a.status == m.BuildingStatus.CLOSED and a.closed_at is not None
        assert recurring.active_mandate(db, unit.id) is None                  # the standing charges were cancelled
        assert len(audit_rows(db, "building_closed", entity_id=a.id)) == 1
        assert "הבניין סגור" in get(client, token_user, path).text
        # a closed building gets no new monthly charges
        from app.billing import jobs  # noqa: F401
        from app.billing.common import billable_buildings

        assert a.id not in [b.id for b in billable_buildings(db)]


def test_editing_one_building_leaves_the_other_untouched(client, db, world):
    """Editing building A never changes building B (the form posts to one building id)."""
    b_before = {c.key: getattr(world["b"], c.key) for c in m.Building.__table__.columns if c.key != "updated_at"}
    post(client, world["admin"], f"/admin/buildings/{world['a'].id}/details", {**NEW, "name": "שם אחר"})
    fresh(db)
    b = db.get(m.Building, world["b"].id)
    assert {c.key: getattr(b, c.key) for c in m.Building.__table__.columns if c.key != "updated_at"} == b_before
