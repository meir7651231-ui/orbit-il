"""The inspection-calendar and weather screens."""
from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.core import files, timeutil
from app.core import models as m
from app.foresight import inspections, weather
from tests.conftest import auth_headers, fresh

HTML = {"Accept": "text/html"}
PDF = b"%PDF-1.4\n% synthetic certificate for tests\n"


def h(user) -> dict:
    return {**auth_headers(user), **HTML}


@pytest.fixture
def clock():
    timeutil.set_clock(lambda: datetime(2027, 1, 4, 10, 0))
    yield


def inspection_id(db, building, key: str) -> int:
    fresh(db)
    return db.scalar(select(m.BuildingInspection.id).where(m.BuildingInspection.building_id == building.id,
                                                           m.BuildingInspection.type_key == key))


def test_the_calendar_says_unknown_until_a_person_enters_a_date_and_never_promises_compliance(client, db, two_buildings, clock):
    a, user = two_buildings["a"], h(two_buildings["committee_a"])
    page = client.get(f"/dashboard/{a.id}/inspections", headers=user).text
    assert "לא ידוע" in page and "בתוקף לפי התאריך שהוזן" not in page
    assert "לא אישור עמידה בדרישות החוק" in page and "לא נבדקו בידי עורך דין" in page
    assert page.count("<dt>נבדק בידי עורך דין</dt><dd>לא</dd>") == len(inspections.CATALOGUE)
    for word in ("מובטח", "אנו מתחייבים", "עומד בדרישות", "תקין לפי החוק"):
        assert word not in page
    target = inspection_id(db, a, "fire_extinguishers")
    future = client.post(f"/dashboard/{a.id}/inspections/{target}/record", data={"done_on": "2027-02-01"}, headers=user, follow_redirects=False)
    assert future.status_code == 303
    assert "לא ידוע" in client.get(f"/dashboard/{a.id}/inspections", headers=user).text
    bad_file = client.post(f"/dashboard/{a.id}/inspections/{target}/record", data={"done_on": "2026-12-01"},
                           files={"certificate": ("cert.exe", b"MZ", "application/octet-stream")}, headers=user, follow_redirects=False)
    assert bad_file.status_code == 303
    fresh(db)
    assert db.get(m.BuildingInspection, target).last_done_on is None
    done = client.post(f"/dashboard/{a.id}/inspections/{target}/record", data={"done_on": "2026-12-01", "notes": "בוצע"},
                       files={"certificate": ("cert.pdf", PDF, "application/pdf")}, headers=user, follow_redirects=False)
    assert done.status_code == 303
    fresh(db)
    row = db.get(m.BuildingInspection, target)
    assert (row.last_done_on, row.next_due) == (date(2026, 12, 1), date(2027, 12, 1)) and files.get_storage().read(row.certificate_file_path) == PDF
    record = db.scalars(select(m.InspectionRecord)).one()
    assert record.recorded_by_person_id == two_buildings["committee_a"].person_id
    page = client.get(f"/dashboard/{a.id}/inspections", headers=user).text
    assert "בתוקף לפי התאריך שהוזן" in page and "1.12.2027" in page
    certificate = client.get(f"/dashboard/{a.id}/inspections/records/{record.id}/certificate", headers=user)
    assert certificate.status_code == 200 and certificate.content == PDF
    # another building's committee cannot read the certificate or write to the inspection, even with its own path
    other = h(two_buildings["committee_b"])
    b = two_buildings["b"]
    assert client.get(f"/dashboard/{b.id}/inspections/records/{record.id}/certificate", headers=other).status_code == 404
    assert client.post(f"/dashboard/{b.id}/inspections/{target}/record", data={"done_on": "2026-12-02"}, headers=other).status_code == 404
    assert client.post(f"/dashboard/{b.id}/inspections/{target}/configure", data={"applicable": "0"}, headers=other).status_code == 404


def test_inspection_settings_are_saved_and_a_vendor_of_another_building_is_refused(client, db, two_buildings, clock):
    a, user = two_buildings["a"], h(two_buildings["committee_a"])
    client.get(f"/dashboard/{a.id}/inspections", headers=user)
    target = inspection_id(db, a, "gas_system")
    vendor = m.Vendor(name="ספק של בניין אחר", trade="other", active=True)
    db.add(vendor)
    db.flush()
    db.add(m.BuildingVendor(building_id=two_buildings["b"].id, vendor_id=vendor.id, trade="other"))
    db.commit()
    refused = client.post(f"/dashboard/{a.id}/inspections/{target}/configure", data={"applicable": "1", "vendor_id": vendor.id}, headers=user)
    assert refused.status_code == 404
    saved = client.post(f"/dashboard/{a.id}/inspections/{target}/configure", data={"applicable": "0", "interval_months": "48"},
                        headers=user, follow_redirects=False)
    assert saved.status_code == 303
    fresh(db)
    row = db.get(m.BuildingInspection, target)
    assert row.applicable is False and row.interval_months == 48
    assert "לא רלוונטי לבניין" in client.get(f"/dashboard/{a.id}/inspections", headers=user).text


def test_weather_settings_tasks_are_opt_in_and_only_the_owner_corrects_the_area(client, db, two_buildings):
    a = two_buildings["a"]
    committee, admin = h(two_buildings["committee_a"]), h(two_buildings["admin"])
    page = client.get(f"/dashboard/{a.id}/weather", headers=committee).text
    assert "מישור החוף המרכזי" in page and "לפי העיר תל אביב" in page and "פיקוד העורף" in page and "checked" not in page
    assert "תיקון אזור האזהרות" not in page and "תיקון אזור האזהרות" in client.get(f"/dashboard/{a.id}/weather", headers=admin).text
    form = {"enabled": "1", "min_level": "red", "notify_residents": "1", "task_gutters": "1", "trade_gutters": "cleaning", "trade_pumps": "bogus"}
    assert client.post(f"/dashboard/{a.id}/weather", data=form, headers=committee, follow_redirects=False).status_code == 303
    fresh(db)
    config = weather.view(db, db.get(m.Building, a.id))
    chosen = {t["key"]: (t["enabled"], t["trade"]) for t in config["tasks"]}
    assert (config["min_level"], config["notify_residents"]) == ("red", True)
    assert chosen["gutters"] == (True, "cleaning") and chosen["pumps"] == (False, "plumbing")
    forbidden = client.post(f"/dashboard/{a.id}/weather", data={**form, "set_areas": "1", "areas": ["negev"]}, headers=committee)
    assert forbidden.status_code == 403
    assert client.post(f"/dashboard/{a.id}/weather", data={**form, "set_areas": "1", "areas": ["negev", "eilat"]}, headers=admin,
                       follow_redirects=False).status_code == 303
    fresh(db)
    config = weather.view(db, db.get(m.Building, a.id))
    assert config["areas"] == ["negev", "eilat"] and config["areas_source"] == "owner"
    assert db.scalars(select(m.AuditLog).where(m.AuditLog.action == "weather_settings_saved")).all()
    assert weather.view(db, two_buildings["b"])["tasks"][0]["enabled"] is False, "building B's settings are its own"
