"""Item 3: people are added and edited, a tenant moves out and another moves in, and a phone
number (the login and WhatsApp identity) changes deliberately. The ledger is compared before
and after every move."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.billing import charges, common, debt, payments, recurring
from app.billing import jobs as billing_jobs
from app.core import auth, messaging, timeutil
from app.core import models as m
from app.core.timeutil import local_today, period_of, utcnow
from app.core.webhooks import get_or_create_conversation
from tests.conftest import auth_headers, fresh, make_phone
from tests.masterdata.conftest import HTML, add_person, audit_rows, err, get, ok, post, units_of
from tests.masterdata.test_units import ledger_snapshot


def rented_unit(db, world) -> tuple[m.Unit, m.Person, m.Person]:
    """Unit 2 of building A: an owner, a tenant who pays, two months of charges, a part
    payment by the tenant, the tenant's standing card charge and an open debt case."""
    a = world["a"]
    unit = units_of(db, a)[1]
    owner_link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id, m.UnitPerson.role == m.UnitRole.OWNER))
    owner_link.is_payer = False
    tenant = add_person(db, "עדי שוכר")
    db.add(m.UnitPerson(unit_id=unit.id, person_id=tenant.id, role=m.UnitRole.TENANT, is_payer=True,
                        from_date=local_today() - timedelta(days=400)))
    current = period_of(local_today())
    charges.create_monthly_charges(db, a.id, common.shift_period(current, -1))
    charges.create_monthly_charges(db, a.id, current)
    common.write_lock(db)
    payments.record_payment(db, building_id=a.id, unit_id=unit.id, amount_agorot=20_000, method="cash_reported", source="manual",
                            payer_person_id=tenant.id)
    recurring.register_mandate(db, unit.id, tenant.id, "mocktok_tenant")
    db.add(m.DebtCase(building_id=a.id, unit_id=unit.id, stage=m.DebtStage.REMINDER1, total_agorot=50_000))
    db.commit()
    return unit, owner_link.person, tenant


def test_tenant_swap_keeps_history_and_leaves_the_ledger_exactly_as_it_was(client, db, world):
    a = world["a"]
    unit, owner, old_tenant = rented_unit(db, world)
    before = ledger_snapshot(db, a.id)
    assert payments.unit_balance(db, unit.id) == 50_000
    page = get(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}").text
    assert "לדירה חוב פתוח של" in page and "500.00 ₪" in page and "נשאר על הדירה גם אחרי ההחלפה" in page
    yesterday = local_today() - timedelta(days=1)
    with timeutil.frozen_time(datetime.combine(local_today(), datetime.min.time()).replace(hour=11)):
        response = post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/tenant-swap",
                        {"last_day": yesterday.isoformat(), "full_name": "מאיה נכנסת", "phone": "054-6000123", "payer": "tenant"})
    message = ok(response)
    assert "מאיה נכנסת" in message and "החוב הפתוח של הדירה (500.00 ₪) נשאר על הדירה" in message
    assert "החיוב הקבוע בכרטיס האשראי של השוכר היוצא בוטל" in message and "הודעת הפתיחה" in message

    after = ledger_snapshot(db, a.id)
    assert after == before                                         # charges, payments, allocations, receipts, balances
    assert payments.unit_balance(db, unit.id) == 50_000
    case = debt.open_case(db, unit.id)
    assert case is not None and case.unit_id == unit.id and case.total_agorot == 50_000      # the debt case stays with the unit
    assert db.scalar(select(m.Payment.payer_person_id).where(m.Payment.unit_id == unit.id)) == old_tenant.id   # who paid: history

    links = db.scalars(select(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id).order_by(m.UnitPerson.id)).all()
    assert len(links) == 3                                         # nothing was deleted
    old_link = next(link for link in links if link.person_id == old_tenant.id)
    assert old_link.to_date == yesterday and old_link.is_payer is False and old_link.role == m.UnitRole.TENANT
    new = db.scalar(select(m.Person).where(m.Person.phone_e164 == "+972546000123"))
    new_link = next(link for link in links if link.person_id == new.id)
    assert new_link.role == m.UnitRole.TENANT and new_link.is_payer and new_link.from_date == local_today() and new_link.to_date is None
    assert db.get(m.Person, old_tenant.id).full_name == "עדי שוכר"         # the person record of the tenant who left is kept
    assert [p.id for p in common.payers_of(db, unit.id)] == [new.id]
    assert [p.id for p in common.unit_people(db, unit.id)] == [owner.id, new.id]
    mandate = db.scalar(select(m.RecurringMandate).where(m.RecurringMandate.unit_id == unit.id))
    assert mandate.status == m.MandateStatus.CANCELLED and recurring.active_mandate(db, unit.id) is None

    # the welcome with the privacy notice went to the new tenant only
    welcome = [row for row in db.scalars(select(m.Outbox)) if row.payload_json.get("template") == "resident_welcome"]
    assert [row.to_phone for row in welcome] == ["+972546000123"]
    # the next payment request goes to the new tenant, not to the one who left
    last_before = db.scalar(select(func.max(m.Outbox.id)))
    sent = billing_jobs.send_payment_request(db, db.get(m.Unit, unit.id), period_of(local_today()))
    assert sent == 1
    assert [row.to_phone for row in db.scalars(select(m.Outbox).where(m.Outbox.id > last_before))] == ["+972546000123"]
    db.rollback()

    actor = f"person:{world['chair'].person_id}"
    swapped = audit_rows(db, "tenant_swapped", entity_id=unit.id)
    assert len(swapped) == 1 and swapped[0].actor == actor and swapped[0].building_id == a.id
    assert swapped[0].after_json["out_person_ids"] == [old_tenant.id] and swapped[0].after_json["in_person_id"] == new.id
    assert swapped[0].after_json["unit_balance_agorot"] == 50_000
    assert audit_rows(db, "unit_person_ended", entity_id=old_link.id)[0].after_json["mandate_cancelled"] is True
    assert audit_rows(db, "unit_person_added", entity_id=new_link.id) and audit_rows(db, "person_created", entity_id=new.id)
    history = get(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}").text
    assert "היסטוריה: מי היה רשום בדירה" in history and "עדי שוכר" in history and "מאיה נכנסת" in history
    # the tenant who left is no longer identified as a resident of the unit
    from app.billing import service

    assert service.units_of_person(db, old_tenant.id) == [] and len(service.units_of_person(db, new.id)) == 1


def test_swap_is_all_or_nothing_and_the_owner_can_be_the_payer(client, db, world):
    a = world["a"]
    unit, owner, old_tenant = rented_unit(db, world)
    before = ledger_snapshot(db, a.id)
    target = f"/dashboard/{a.id}/setup/units/{unit.id}/tenant-swap"
    yesterday = (local_today() - timedelta(days=1)).isoformat()
    for form, expected in (({"last_day": yesterday, "full_name": "", "phone": "054-6000123"}, "חובה למלא: שם מלא"),
                           ({"last_day": yesterday, "full_name": "מאיה", "phone": "054-60"}, "אינו תקין"),
                           ({"last_day": (local_today() + timedelta(days=3)).isoformat(), "full_name": "מאיה"}, "אינו יכול להיות בעתיד"),
                           ({"last_day": "2001-01-01", "full_name": "מאיה"}, "לפני יום הכניסה")):
        assert expected in err(post(client, world["chair"], target, form)), form
    fresh(db)
    link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.person_id == old_tenant.id))
    assert link.to_date is None and link.is_payer and recurring.active_mandate(db, unit.id) is not None      # nothing half done
    assert db.scalar(select(func.count()).select_from(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id)) == 2
    assert ledger_snapshot(db, a.id) == before

    ok(post(client, world["chair"], target, {"last_day": yesterday, "full_name": "מאיה נכנסת", "phone": "", "payer": "owner"}))
    fresh(db)
    assert [p.id for p in common.payers_of(db, unit.id)] == [owner.id]
    assert ledger_snapshot(db, a.id) == before
    # a unit without a tenant has nothing to swap
    assert "לא רשום שוכר" in err(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{units_of(db, a)[2].id}/tenant-swap",
                                     {"last_day": yesterday, "full_name": "מישהו"}))


def test_tenant_leaves_without_a_replacement_and_the_owner_becomes_the_payer(client, db, world):
    a = world["a"]
    unit, owner, tenant = rented_unit(db, world)
    before = ledger_snapshot(db, a.id)
    link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.person_id == tenant.id))
    message = ok(post(client, world["member"], f"/dashboard/{a.id}/setup/units/{unit.id}/people/{link.id}/end",
                      {"last_day": (local_today() - timedelta(days=2)).isoformat()}))
    assert "כבר לא רשום/ה בדירה" in message and "נשאר על הדירה" in message and "בוטל" in message
    fresh(db)
    assert [p.id for p in common.payers_of(db, unit.id)] == [owner.id] and ledger_snapshot(db, a.id) == before
    assert "כבר אינו רשום" in err(post(client, world["member"], f"/dashboard/{a.id}/setup/units/{unit.id}/people/{link.id}/end", {}))
    # the last owner cannot be ended: debt letters need a registered owner
    owner_link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.person_id == owner.id, m.UnitPerson.unit_id == unit.id))
    assert "חייב להיות בעלים רשום" in err(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/people/{owner_link.id}/end", {}))
    # a sale: the new owner is added first, then the old one is ended
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/people",
            {"role": "owner", "full_name": "קונה חדש", "phone": "050-8881234", "is_payer": "1"}))
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/people/{owner_link.id}/end", {}))
    fresh(db)
    buyer = db.scalar(select(m.Person).where(m.Person.full_name == "קונה חדש"))
    assert [p.id for p in common.owners_of(db, unit.id)] == [buyer.id] and [p.id for p in common.payers_of(db, unit.id)] == [buyer.id]
    assert ledger_snapshot(db, a.id) == before and payments.unit_balance(db, unit.id) == 50_000
    # a link of another unit cannot be ended through this unit's address
    other_link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.unit_id == units_of(db, a)[2].id))
    assert post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/people/{other_link.id}/end", {}).status_code == 404


def test_adding_a_person_validates_and_never_borrows_a_person_of_another_building(client, db, world):
    a, b = world["a"], world["b"]
    unit = units_of(db, a)[1]
    target = f"/dashboard/{a.id}/setup/units/{unit.id}/people"
    for form, expected in (({"role": "tenant", "full_name": "", "phone": "050-1112233"}, "חובה למלא: שם מלא"),
                           ({"role": "tenant", "full_name": "רון", "phone": "050-11"}, "אינו תקין"),
                           ({"role": "tenant", "full_name": "רון", "phone": "+1 212 555 0100"}, "אינו תקין"),
                           ({"role": "guest", "full_name": "רון"}, "הקשר לדירה"),
                           ({"role": "tenant", "full_name": "רון", "from_date": (local_today() + timedelta(days=1)).isoformat()}, "בעתיד")):
        assert expected in err(post(client, world["chair"], target, form)), form
    stranger = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                         .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == b.id))
    refused = err(post(client, world["chair"], target, {"role": "tenant", "full_name": "רון", "phone": stranger.phone_e164}))
    assert "אינו מהבניין הזה" in refused and stranger.full_name not in refused        # the name of B's resident is not shown
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id)) == 1
    # the admin may connect the same person (an owner of apartments in two buildings); the existing record is used
    note = ok(post(client, world["admin"], target, {"role": "owner", "full_name": "שם אחר", "phone": stranger.phone_e164}))
    assert "נעשה שימוש ברשומה הקיימת" in note
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Person).where(m.Person.phone_e164 == stranger.phone_e164)) == 1
    assert db.get(m.Person, stranger.id).full_name == stranger.full_name
    assert "כבר רשום/ה בדירה" in err(post(client, world["admin"], target, {"role": "owner", "full_name": "x", "phone": stranger.phone_e164}))
    # a phone that is already in this building reuses the record; the number is stored normalised
    ok(post(client, world["chair"], target, {"role": "tenant", "full_name": "דייר חדש", "phone": "052 700-11 22"}))
    fresh(db)
    assert db.scalar(select(m.Person.phone_e164).where(m.Person.full_name == "דייר חדש")) == "+972527001122"
    # who pays
    links = db.scalars(select(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id).order_by(m.UnitPerson.id)).all()
    tenant_link = links[-1]
    ok(post(client, world["member"], f"/dashboard/{a.id}/setup/units/{unit.id}/payer", {"link_id": str(tenant_link.id)}))
    fresh(db)
    assert [p.full_name for p in common.payers_of(db, unit.id)] == ["דייר חדש"]
    assert audit_rows(db, "unit_payer_changed", building_id=a.id)[0].after_json["payer_link_ids"] == [tenant_link.id]
    assert "אינו רשום בדירה" in err(post(client, world["member"], f"/dashboard/{a.id}/setup/units/{unit.id}/payer", {"link_id": "99999"}))


def test_phone_change_moves_the_login_and_whatsapp_identity_and_revokes_sessions(client, db, world):
    a = world["a"]
    owner_user = world["owner"]
    person = db.get(m.Person, owner_user.person_id)
    old_phone, new_phone = person.phone_e164, "+972541239876"
    old_token = auth_headers(owner_user)
    assert client.get("/auth/me", headers=old_token).status_code == 200
    with timeutil.frozen_time(datetime(2027, 1, 12, 23, 30)):                 # at night: proactive messages wait in the queue
        waiting = messaging.send_text(db, old_phone, "בקשת תשלום שממתינה לבוקר", building_id=a.id, essential=True)
        conversation = get_or_create_conversation(db, old_phone)
        auth.request_login_code(db, old_phone)
        db.commit()
        assert waiting.status == m.OutboxStatus.QUEUED and db.get(m.User, owner_user.id).otp_hash is not None
        target = f"/dashboard/{a.id}/setup/people/{person.id}"
        page = get(client, world["chair"], target)
        assert page.status_code == 200 and "מנתקת את הכניסות הפתוחות" in page.text
        message = ok(post(client, world["chair"], target, {"full_name": "בעל דירה א (שם מתוקן)", "phone": "054-123 9876", "email": "owner@example.org",
                                                            "comms_level": "all"}))
    assert "מספר הטלפון הוחלף" in message and "נותקו" in message
    fresh(db)
    person = db.get(m.Person, person.id)
    assert person.phone_e164 == new_phone and person.full_name == "בעל דירה א (שם מתוקן)" and person.email == "owner@example.org"
    user = db.get(m.User, owner_user.id)
    assert user.otp_hash is None and user.sessions_valid_from is not None       # the pending code and the sessions are dead
    assert client.get("/auth/me", headers=old_token).status_code == 401
    assert db.get(m.Outbox, waiting.id).to_phone == new_phone                   # the waiting message follows the person
    assert db.get(m.Conversation, conversation.id).phone_e164 == new_phone and db.get(m.Conversation, conversation.id).person_id == person.id
    # the old number is nobody now: no login code, and a message from it starts a new, unidentified conversation
    assert auth.request_login_code(db, old_phone) is False and auth.request_login_code(db, new_phone) is True
    stranger = get_or_create_conversation(db, old_phone)
    assert stranger.id != conversation.id and stranger.person_id is None
    db.rollback()
    revoked = audit_rows(db, "sessions_revoked", entity_id=owner_user.id)
    assert revoked and revoked[-1].after_json == {"reason": "phone_changed"}
    updated = audit_rows(db, "person_updated", entity_id=person.id)
    assert len(updated) == 1 and updated[0].actor == f"person:{world['chair'].person_id}" and updated[0].building_id == a.id
    assert updated[0].before_json["phone_e164"] == old_phone and updated[0].after_json["phone_e164"] == new_phone
    assert updated[0].before_json["full_name"] == "בעל דירה א"

    target = f"/dashboard/{a.id}/setup/people/{person.id}"
    taken = db.scalar(select(m.Person.phone_e164).where(m.Person.id != person.id, m.Person.phone_e164.is_not(None)))
    for form, expected in (({"full_name": "x", "phone": "054"}, "אינו תקין"), ({"full_name": "", "phone": "054-1239876"}, "חובה למלא: שם מלא"),
                           ({"full_name": "x", "phone": taken}, "כבר רשום במערכת על אדם אחר"),
                           ({"full_name": "x", "phone": "054-1239876", "email": "not-an-email"}, "הדואר האלקטרוני"),
                           ({"full_name": "x", "phone": "054-1239876", "comms_level": "loud"}, "סוג ההודעות")):
        assert expected in err(post(client, world["chair"], target, form)), form
    assert "לא היה מה לשנות" in ok(post(client, world["chair"], target, {"full_name": "בעל דירה א (שם מתוקן)", "phone": "054-1239876",
                                                                          "email": "owner@example.org", "comms_level": "all"}))
    fresh(db)
    assert db.get(m.Person, person.id).phone_e164 == new_phone and len(audit_rows(db, "person_updated", entity_id=person.id)) == 1


def test_comms_level_is_honoured_and_the_screen_cannot_undo_a_residents_opt_out(client, db, world):
    a = world["a"]
    unit = units_of(db, a)[0]
    person = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id).where(m.UnitPerson.unit_id == unit.id))
    target = f"/dashboard/{a.id}/setup/people/{person.id}"
    form = {"full_name": person.full_name, "phone": person.phone_e164}
    ok(post(client, world["member"], target, {**form, "comms_level": "essential_only"}))
    fresh(db)
    assert db.get(m.Person, person.id).comms_level == m.CommsLevel.ESSENTIAL_ONLY
    assert audit_rows(db, "person_updated", entity_id=person.id)[0].after_json == {"comms_level": "essential_only"}
    # the queue honours it: a service message is suppressed, a billing message is not
    with timeutil.frozen_time(datetime(2027, 1, 12, 11, 0)):
        assert messaging.send_text(db, person.phone_e164, "עדכון על ניקיון", building_id=a.id).status == m.OutboxStatus.SUPPRESSED
        assert messaging.send_text(db, person.phone_e164, "בקשת תשלום", building_id=a.id, essential=True).status != m.OutboxStatus.SUPPRESSED
    db.rollback()
    refused = err(post(client, world["admin"], target, {**form, "comms_level": "all"}))
    assert "הסר" in refused and "הצטרף" in refused
    page = get(client, world["admin"], target).text
    assert 'value="all"' not in page and "רק הוא עצמו יכול לחזור" in page
    ok(post(client, world["admin"], target, {**form, "full_name": "שם חדש", "comms_level": "essential_only"}))
    fresh(db)
    assert db.get(m.Person, person.id).comms_level == m.CommsLevel.ESSENTIAL_ONLY and db.get(m.Person, person.id).full_name == "שם חדש"
    # a person who moves in keeps the level he chose (the existing record is reused, not reset)
    other_unit = units_of(db, a)[1]
    ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{other_unit.id}/people",
            {"role": "tenant", "full_name": "שם חדש", "phone": person.phone_e164}))
    fresh(db)
    assert db.get(m.Person, person.id).comms_level == m.CommsLevel.ESSENTIAL_ONLY


def test_a_committee_user_cannot_retype_the_identity_of_another_login(client, db, world):
    a, b = world["a"], world["b"]
    chair_person, admin_person = world["chair"].person_id, world["admin"].person_id
    form = {"full_name": "זהות גנובה", "phone": make_phone(), "comms_level": "all"}
    # a fellow committee member (also oneself): the admin only
    for person_id in (chair_person, world["member"].person_id):
        for user in (world["chair"], world["member"]):
            assert post(client, user, f"/dashboard/{a.id}/setup/people/{person_id}", form).status_code == 403
    page = get(client, world["member"], f"/dashboard/{a.id}/setup/people/{chair_person}")
    assert page.status_code == 200 and "מעדכן רק מנהל החברה" in page.text and "<form method=\"post\" action=\"/dashboard/1/setup/people" not in page.text
    # the company owner's own record is not part of any building
    assert post(client, world["chair"], f"/dashboard/{a.id}/setup/people/{admin_person}", form).status_code == 404
    # a person who also belongs to another building: the admin only
    shared = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                       .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == b.id))
    db.add(m.UnitPerson(unit_id=units_of(db, a)[2].id, person_id=shared.id, role=m.UnitRole.TENANT, is_payer=False))
    db.commit()
    assert post(client, world["chair"], f"/dashboard/{a.id}/setup/people/{shared.id}", form).status_code == 403
    # people of another building: 404 through the own building, 403 on the other building's address
    b_person = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                         .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == b.id, m.Person.id != shared.id))
    assert get(client, world["chair"], f"/dashboard/{a.id}/setup/people/{b_person.id}").status_code == 404
    assert post(client, world["chair"], f"/dashboard/{a.id}/setup/people/{b_person.id}", form).status_code == 404
    assert post(client, world["chair"], f"/dashboard/{b.id}/setup/people/{b_person.id}", form).status_code == 403
    assert get(client, world["chair"], f"/dashboard/{b.id}/setup/people").status_code == 403
    # an apartment owner edits nothing, not even himself
    for path in (f"/dashboard/{a.id}/setup", f"/dashboard/{a.id}/setup/people", f"/dashboard/{a.id}/setup/people/{world['owner'].person_id}",
                 f"/dashboard/{a.id}/setup/tasks"):
        assert get(client, world["owner"], path).status_code == 403
    assert post(client, world["owner"], f"/dashboard/{a.id}/setup/people/{world['owner'].person_id}", form).status_code == 403
    assert client.post(f"/dashboard/{a.id}/setup/people/{chair_person}", data=form, headers=HTML).status_code == 401
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Person).where(m.Person.full_name == "זהות גנובה")) == 0
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "person_updated")) == 0

    # the admin does it, and the member's sessions end; a committee member must keep a phone
    old_token = auth_headers(world["chair"])
    assert "חובה למלא" in err(post(client, world["admin"], f"/dashboard/{a.id}/setup/people/{chair_person}", {"full_name": "יו\"ר", "phone": ""}))
    message = ok(post(client, world["admin"], f"/dashboard/{a.id}/setup/people/{chair_person}", {"full_name": "יושבת ראש א", "phone": "050-4443322"}))
    assert "נותקו" in message and client.get("/auth/me", headers=old_token).status_code == 401
    fresh(db)
    assert db.get(m.Person, chair_person).phone_e164 == "+972504443322"
    assert utcnow() >= db.get(m.User, world["chair"].id).sessions_valid_from


def test_people_list_searches_and_pages(client, db, world):
    a = world["a"]
    unit = units_of(db, a)[0]
    for index in range(40):
        person = add_person(db, f"דייר מספר {index:02d}")
        db.add(m.UnitPerson(unit_id=unit.id, person_id=person.id, role=m.UnitRole.TENANT, is_payer=False))
    gone = add_person(db, "דייר שעזב")
    db.add(m.UnitPerson(unit_id=unit.id, person_id=gone.id, role=m.UnitRole.TENANT, is_payer=False,
                        to_date=local_today() - timedelta(days=30)))
    db.commit()
    first = get(client, world["member"], f"/dashboard/{a.id}/setup/people").text
    assert "1 עד 30 מתוך 47 אנשים" in first and "page=2" in first and "חסוי" in first
    second = get(client, world["member"], f"/dashboard/{a.id}/setup/people?page=2").text
    assert "31 עד 47 מתוך 47" in second and "דייר שעזב" in second and "עזב/ה" in second
    found = get(client, world["member"], f"/dashboard/{a.id}/setup/people?q=מספר 07").text
    assert "דייר מספר 07" in found and "דייר מספר 08" not in found
    by_phone = get(client, world["member"], f"/dashboard/{a.id}/setup/people?q={gone.phone_e164[-7:]}").text
    assert "דייר שעזב" in by_phone and "דייר מספר 07" not in by_phone
    assert "לא נמצא אדם" in get(client, world["member"], f"/dashboard/{a.id}/setup/people?q=אין כזה").text
    # the people of building B never appear in A's list
    b_names = [p.full_name for p in db.scalars(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                                               .join(m.Unit, m.Unit.id == m.UnitPerson.unit_id).where(m.Unit.building_id == world["b"].id))]
    everything = first + second
    assert b_names and not any(name in everything for name in b_names)
