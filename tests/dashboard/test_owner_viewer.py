"""Acceptance criterion 6: an owner_viewer sees only the statement of his or her own unit;
a tenant gets no access to the reports. Also who gets a login at all."""
from __future__ import annotations

from sqlalchemy import select

from app.adapters import factory
from app.core import auth, files
from app.core import models as m
from app.dashboard import reports
from tests.conftest import auth_headers, fresh, make_phone
from tests.dashboard.conftest import HTML, hidden, login


def add_report(db, building: m.Building, status: str = "sent", period: str = "2026-10") -> m.MonthlyReport:
    storage = files.get_storage()
    report = m.MonthlyReport(
        building_id=building.id, period=period, status=status,
        committee_pdf_path=storage.save(files.building_key(building.id, "reports", "c.pdf"), b"%PDF-1.4 committee: debt per unit"),
        residents_pdf_path=storage.save(files.building_key(building.id, "reports", "r.pdf"), b"%PDF-1.4 residents: total only"))
    db.add(report)
    db.flush()
    return report


def test_owner_viewer_sees_only_the_own_statement_and_the_residents_reports(client, db, two_buildings):
    a, b, owner = two_buildings["a"], two_buildings["b"], two_buildings["owner_a"]
    units_a = list(db.scalars(select(m.Unit).where(m.Unit.building_id == a.id).order_by(m.Unit.id)))
    mine, neighbour = units_a[0], units_a[1]
    unit_b = db.scalar(select(m.Unit).where(m.Unit.building_id == b.id))
    db.add_all([m.Charge(building_id=a.id, unit_id=mine.id, period="2026-11", amount_agorot=35_000, description="תשלום חודשי"),
                m.Charge(building_id=a.id, unit_id=neighbour.id, period="2026-11", amount_agorot=77_700, description="חוב של שכן")])
    report_a, report_b = add_report(db, a), add_report(db, b)
    draft = add_report(db, a, status="draft", period="2026-11")
    expense_a = m.Expense(building_id=a.id, category="ניקיון", amount_agorot=10_000, invoice_number="A-1", status="paid")
    expense_b = m.Expense(building_id=b.id, category="ניקיון", amount_agorot=10_000, invoice_number="B-1", status="paid")
    upload = m.Document(building_id=a.id, doc_type="land_registry_extract", title="נסח", file_path="x/none.pdf")
    db.add_all([expense_a, expense_b, upload])
    db.commit()
    headers = {**auth_headers(owner), **HTML}

    home = client.get("/owner", headers=headers)
    assert home.status_code == 200 and f"/owner/units/{mine.id}" in home.text and f"/owner/reports/{report_a.id}.pdf" in home.text
    assert f"/owner/units/{neighbour.id}" not in home.text and f"/owner/reports/{draft.id}.pdf" not in home.text
    statement = client.get(f"/owner/units/{mine.id}", headers=headers)
    assert statement.status_code == 200 and "350.00" in statement.text and "777.00" not in statement.text
    assert client.get(f"/owner/units/{mine.id}/statement.csv", headers=headers).status_code == 200
    assert client.get(f"/owner/units/{mine.id}/statement.pdf", headers=headers).content[:5] == b"%PDF-"

    # nothing of a neighbour, nothing of another building
    for path in (f"/owner/units/{neighbour.id}", f"/owner/units/{neighbour.id}/statement.csv", f"/owner/units/{unit_b.id}",
                 f"/owner/units/{unit_b.id}/statement.pdf", f"/owner/reports/{report_b.id}.pdf", f"/owner/reports/{draft.id}.pdf",
                 f"/owner/expenses/{expense_b.id}/invoice", f"/owner/documents/{upload.id}/file",
                 f"/owner/units/{unit_b.id}/half-year.pdf?year=2026&half=2"):
        assert client.get(path, headers=headers).status_code == 404, path
    # the reports: the residents' version only, and only once sent
    assert client.get(f"/owner/reports/{report_a.id}.pdf", headers=headers).content == b"%PDF-1.4 residents: total only"
    assert client.get(f"/owner/expenses/{expense_a.id}/invoice", headers=headers).status_code == 200
    half = client.get(f"/owner/units/{mine.id}/half-year.pdf?year=2026&half=2", headers=headers)
    assert half.status_code == 200 and half.content[:5] == b"%PDF-"
    # the committee dashboard, the committee version and the admin area stay closed
    for path in (f"/dashboard/{a.id}", f"/dashboard/{a.id}/debtors", f"/dashboard/{a.id}/units/{mine.id}",
                 f"/dashboard/{a.id}/reports/{report_a.id}/committee.pdf", f"/dashboard/{a.id}/reports/{report_a.id}/residents.pdf",
                 f"/dashboard/{a.id}/export", "/admin", "/admin/jobs"):
        assert client.get(path, headers=headers).status_code == 403, path
    fresh(db)
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "report_downloaded")).after_json == {"version": "residents"}


def test_a_tenant_gets_no_login_and_no_reports(client, db, two_buildings):
    a = two_buildings["a"]
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == a.id))
    tenant = m.Person(full_name="שוכר", phone_e164=make_phone())
    db.add(tenant)
    db.flush()
    db.add(m.UnitPerson(unit_id=unit.id, person_id=tenant.id, role=m.UnitRole.TENANT, is_payer=True))
    report = add_report(db, a)
    db.commit()

    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    asked = client.post("/login", data={"phone": "0" + tenant.phone_e164[4:], "login_token": token}, headers=HTML)
    assert asked.status_code == 200 and factory.get_messaging().sent == [], "same screen, but no code is sent"
    fresh(db)
    assert db.scalar(select(m.User).where(m.User.person_id == tenant.id)) is None

    # even if a users row existed for the tenant, the owner area and the reports stay closed
    forced = m.User(person_id=tenant.id, role="owner_viewer")
    db.add(forced)
    db.commit()
    headers = {**auth_headers(forced), **HTML}
    for path in ("/owner", f"/owner/units/{unit.id}", f"/owner/reports/{report.id}.pdf", f"/dashboard/{a.id}/reports"):
        assert client.get(path, headers=headers).status_code == 403, path
    page = client.get("/owner", headers=headers)
    assert "מיועד לבעלי דירות" in page.text and 'dir="rtl"' in page.text


def test_an_owner_and_a_committee_member_get_their_user_on_the_first_login(client, db, two_buildings):
    a = two_buildings["a"]
    unit = list(db.scalars(select(m.Unit).where(m.Unit.building_id == a.id).order_by(m.Unit.id)))[2]
    owner = unit.unit_persons[0].person
    assert db.scalar(select(m.User).where(m.User.person_id == owner.id)) is None
    assert login(client, "0" + owner.phone_e164[4:]) == "/owner"
    fresh(db)
    created = db.scalar(select(m.User).where(m.User.person_id == owner.id))
    assert created.role == m.UserRole.OWNER_VIEWER
    assert client.get(f"/owner/units/{unit.id}", headers=HTML).status_code == 200
    assert client.get(f"/dashboard/{a.id}", headers=HTML).status_code == 403
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "user_created")).after_json["role"] == "owner_viewer"

    # elected to the committee later: the next login is a committee login
    db.add(m.CommitteeMember(building_id=a.id, person_id=owner.id, role="member", can_approve=False))
    db.commit()
    auth.auth_limiter.reset()
    from datetime import timedelta

    from app.core import timeutil

    with timeutil.frozen_time(timeutil.utcnow() + timedelta(minutes=5)):
        assert login(client, "0" + owner.phone_e164[4:]) == f"/dashboard/{a.id}"
        page = client.get(f"/dashboard/{a.id}", headers=HTML)
        assert page.status_code == 200 and "הדירה שלי" in page.text
    # a person who is neither gets nothing
    stranger = m.Person(full_name="זר", phone_e164=make_phone())
    db.add(stranger)
    db.commit()
    before = len(factory.get_messaging().sent)
    client.cookies.clear()
    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    client.post("/login", data={"phone": "0" + stranger.phone_e164[4:], "login_token": token}, headers=HTML)
    assert len(factory.get_messaging().sent) == before
    assert reports.report_recipients(db, a.id)[0], "the committee of the building"
