"""Item 4: committee members, roles and approval rights. A building is never left with
nobody who may approve."""
from __future__ import annotations

from sqlalchemy import select

from app.billing import common
from app.core import auth
from app.core import models as m
from app.dashboard import masterdata
from tests.conftest import auth_headers, fresh
from tests.masterdata.conftest import add_person, audit_rows, err, get, ok, post, units_of


def member_row(db, building, user) -> m.CommitteeMember:
    return db.scalar(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id,
                                                     m.CommitteeMember.person_id == user.person_id))


def test_admin_adds_members_from_the_building_and_from_outside(client, db, world):
    a = world["a"]
    path = f"/admin/buildings/{a.id}/committee"
    page = get(client, world["admin"], path)
    assert page.status_code == 200 and "רק חבר נציגות אחד רשאי לאשר" in page.text and "יושבת ראש א" in page.text
    resident = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                         .where(m.UnitPerson.unit_id == units_of(db, a)[1].id))
    message = ok(post(client, world["admin"], path, {"person_id": str(resident.id), "role": "treasurer", "can_approve": "1",
                                                     "is_bank_signatory": "1"}))
    assert resident.full_name in message
    ok(post(client, world["admin"], path, {"full_name": "נציג מבחוץ", "phone": "053-2224455", "role": "member"}))
    fresh(db)
    members = masterdata.committee_members(db, a.id)
    assert len(members) == 4
    treasurer = next(mm for mm in members if mm.person_id == resident.id)
    assert (treasurer.role, treasurer.can_approve, treasurer.is_bank_signatory) == (m.CommitteeRole.TREASURER, True, True)
    outsider = next(mm for mm in members if mm.person.full_name == "נציג מבחוץ")
    assert outsider.person.phone_e164 == "+972532224455" and outsider.can_approve is False
    assert {p.id for p in common.committee_people(db, a.id, approvers=True)} == {world["chair"].person_id, resident.id}
    added = audit_rows(db, "committee_member_added", building_id=a.id)
    assert len(added) == 2 and added[0].actor == f"person:{world['admin'].person_id}"
    assert added[0].after_json == {"person_id": resident.id, "role": "treasurer", "can_approve": True, "is_bank_signatory": True}
    # the new member can log in: the first code request creates the user with the committee role
    from app.dashboard import auth_otp

    assert auth_otp.ensure_user(db, "053-2224455").role == m.UserRole.COMMITTEE
    db.rollback()

    for form, expected in (({"person_id": str(resident.id), "role": "member"}, "כבר חבר/ת נציגות"),
                           ({"full_name": "בלי טלפון", "phone": "", "role": "member"}, "חובה למלא: מספר הטלפון"),
                           ({"full_name": "טלפון שגוי", "phone": "03", "role": "member"}, "אינו תקין"),
                           ({"full_name": "", "phone": "050-1111999", "role": "member"}, "חובה למלא: שם מלא"),
                           ({"full_name": "יו\"ר שני", "phone": "050-1111999", "role": "chair"}, "כבר יש יושב/ת ראש"),
                           ({"full_name": "תפקיד", "phone": "050-1111999", "role": "king"}, "התפקיד"),
                           ({"person_id": "999999", "role": "member"}, "אינו רשום בבניין הזה")):
        assert expected in err(post(client, world["admin"], path, form)), form
    stranger = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                         .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == world["b"].id))
    assert "אינו רשום בבניין הזה" in err(post(client, world["admin"], path, {"person_id": str(stranger.id), "role": "member"}))
    fresh(db)
    assert len(masterdata.committee_members(db, a.id)) == 4


def test_building_is_never_left_without_someone_who_may_approve(client, db, world):
    a = world["a"]
    chair = member_row(db, a, world["chair"])
    path = f"/admin/buildings/{a.id}/committee"
    # the only approver cannot be removed, and the right cannot be taken away
    removed = err(post(client, world["admin"], f"{path}/{chair.id}/remove", {"confirm": "1"}))
    assert "אי אפשר להשאיר את הבניין בלי חבר נציגות שרשאי לאשר" in removed and "קודם מוסיפים" in removed
    unchecked = err(post(client, world["admin"], f"{path}/{chair.id}", {"role": "chair", "is_bank_signatory": "1"}))
    assert "אי אפשר להשאיר את הבניין בלי חבר נציגות שרשאי לאשר" in unchecked
    fresh(db)
    chair = member_row(db, a, world["chair"])
    assert chair is not None and chair.can_approve is True and common.is_committee_approver(db, a.id, world["chair"].person_id)
    assert audit_rows(db, "committee_member_removed") == [] and audit_rows(db, "committee_member_updated") == []
    # a member without the right may go, and that changes nothing about the rule
    plain = member_row(db, a, world["member"])
    assert "תיבת האישור" in err(post(client, world["admin"], f"{path}/{plain.id}/remove", {}))
    ok(post(client, world["admin"], f"{path}/{plain.id}/remove", {"confirm": "1"}))
    assert "אי אפשר להשאיר" in err(post(client, world["admin"], f"{path}/{chair.id}/remove", {"confirm": "1"}))

    # once a second approver exists, the first may be removed; then the second is the last one
    fresh(db)
    second = add_person(db, "מאשר שני")
    db.add(m.UnitPerson(unit_id=units_of(db, a)[2].id, person_id=second.id, role=m.UnitRole.OWNER, is_payer=False))
    db.commit()
    ok(post(client, world["admin"], path, {"person_id": str(second.id), "role": "treasurer", "can_approve": "1"}))
    old_token = auth_headers(world["chair"])
    assert client.get(f"/api/buildings/{a.id}", headers=old_token).status_code == 200
    message = ok(post(client, world["admin"], f"{path}/{chair.id}/remove", {"confirm": "1"}))
    assert "הוסר/ה מהנציגות" in message and "נותקו" in message
    fresh(db)
    assert member_row(db, a, world["chair"]) is None
    assert [p.id for p in common.committee_people(db, a.id, approvers=True)] == [second.id]
    # the removed member: old sessions are dead, and a new login no longer opens the building
    assert client.get(f"/api/buildings/{a.id}", headers=old_token).status_code == 401
    user = db.get(m.User, world["chair"].id)
    assert user.role == m.UserRole.OWNER_VIEWER and user.active
    new_token = {"Authorization": f"Bearer {auth.create_session_token(user.id, after=user.sessions_valid_from)}"}
    assert client.get(f"/api/buildings/{a.id}", headers=new_token).status_code == 403
    assert client.get(f"/dashboard/{a.id}/setup/units", headers=new_token).status_code == 403
    removed_rows = audit_rows(db, "committee_member_removed", building_id=a.id)
    assert len(removed_rows) == 2 and removed_rows[-1].before_json["person_id"] == world["chair"].person_id
    assert audit_rows(db, "sessions_revoked", entity_id=user.id)[-1].after_json == {"reason": "committee_member_removed"}
    last = db.scalar(select(m.CommitteeMember).where(m.CommitteeMember.person_id == second.id))
    assert "אי אפשר להשאיר" in err(post(client, world["admin"], f"{path}/{last.id}/remove", {"confirm": "1"}))
    assert "אי אפשר להשאיר" in err(post(client, world["admin"], f"{path}/{last.id}", {"role": "treasurer"}))


def test_roles_and_rights_are_edited_and_audited(client, db, world):
    a = world["a"]
    plain = member_row(db, a, world["member"])
    path = f"/admin/buildings/{a.id}/committee/{plain.id}"
    assert "כבר יש יושב/ת ראש" in err(post(client, world["admin"], path, {"role": "chair"}))
    ok(post(client, world["admin"], path, {"role": "treasurer", "can_approve": "1", "is_bank_signatory": "1"}))
    fresh(db)
    plain = member_row(db, a, world["member"])
    assert (plain.role, plain.can_approve, plain.is_bank_signatory) == (m.CommitteeRole.TREASURER, True, True)
    updated = audit_rows(db, "committee_member_updated", entity_id=plain.id)
    assert len(updated) == 1 and updated[0].before_json == {"role": "member", "can_approve": False, "is_bank_signatory": False}
    assert updated[0].after_json == {"role": "treasurer", "can_approve": True, "is_bank_signatory": True, "person_id": plain.person_id}
    # now the chair's right can be taken away, because another approver exists
    chair = member_row(db, a, world["chair"])
    ok(post(client, world["admin"], f"/admin/buildings/{a.id}/committee/{chair.id}", {"role": "chair"}))
    fresh(db)
    assert member_row(db, a, world["chair"]).can_approve is False
    # the right takes effect at once: the chair can no longer change a monthly fee
    unit = units_of(db, a)[0]
    assert post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/fee", {"monthly_fee": "400"}).status_code == 403
    assert "400.00" in ok(post(client, world["member"], f"/dashboard/{a.id}/setup/units/{unit.id}/fee", {"monthly_fee": "400"}))


def test_committee_cannot_change_the_committee_and_members_of_other_buildings_are_out_of_reach(client, db, world):
    a, b = world["a"], world["b"]
    chair = member_row(db, a, world["chair"])
    plain = member_row(db, a, world["member"])
    other = member_row(db, b, world["committee_b"])
    form = {"role": "chair", "can_approve": "1", "is_bank_signatory": "1", "confirm": "1", "full_name": "חדש", "phone": "050-3334455"}
    for user in (world["chair"], world["member"], world["committee_b"], world["owner"]):
        assert get(client, user, f"/admin/buildings/{a.id}/committee").status_code == 403
        assert post(client, user, f"/admin/buildings/{a.id}/committee", form).status_code == 403
        assert post(client, user, f"/admin/buildings/{a.id}/committee/{plain.id}", form).status_code == 403      # no self-promotion
        assert post(client, user, f"/admin/buildings/{a.id}/committee/{chair.id}/remove", form).status_code == 403
    # a member of B is not reachable through A's address, even for the admin
    assert post(client, world["admin"], f"/admin/buildings/{a.id}/committee/{other.id}", form).status_code == 404
    assert post(client, world["admin"], f"/admin/buildings/{a.id}/committee/{other.id}/remove", form).status_code == 404
    fresh(db)
    assert member_row(db, a, world["member"]).can_approve is False and member_row(db, b, world["committee_b"]) is not None
    assert len(masterdata.committee_members(db, a.id)) == 2
    # the committee sees its own members, read only, on the hub
    hub = get(client, world["member"], f"/dashboard/{a.id}/setup").text
    assert "חברי הנציגות" in hub and "יושבת ראש א" in hub and "/admin/" not in hub
