"""Item 2: units are added, edited and taken out of use from the screens, and a changed
monthly fee reaches future charges only. The ledger is compared before and after."""
from __future__ import annotations

from sqlalchemy import func, select

from app.billing import charges, common, company_billing, ledger, payments, recurring
from app.core import models as m
from app.core.timeutil import local_today, period_of
from tests.conftest import fresh
from tests.masterdata.conftest import audit_rows, err, get, ok, post, units_of


def ledger_snapshot(db, building_id: int) -> dict:
    """Every money row of the building, as plain values."""
    fresh(db)
    return {
        "charges": [(c.id, c.unit_id, c.period, c.type.value, c.amount_agorot, c.status.value, str(c.due_date))
                    for c in db.scalars(select(m.Charge).where(m.Charge.building_id == building_id).order_by(m.Charge.id))],
        "payments": [(p.id, p.unit_id, p.payer_person_id, p.amount_agorot, p.method.value, p.receipt_id)
                     for p in db.scalars(select(m.Payment).where(m.Payment.building_id == building_id).order_by(m.Payment.id))],
        "allocations": [(a.id, a.payment_id, a.charge_id, a.amount_agorot)
                        for a in db.scalars(select(m.PaymentAllocation).join(m.Payment, m.Payment.id == m.PaymentAllocation.payment_id)
                                            .where(m.Payment.building_id == building_id).order_by(m.PaymentAllocation.id))],
        "receipts": [(r.id, r.number, r.payment_id) for r in db.scalars(select(m.Receipt).where(m.Receipt.building_id == building_id)
                                                                         .order_by(m.Receipt.id))],
        "balances": [(unit.id, balance) for unit, balance in ledger.unit_balances(db, building_id)],
    }


def charged_building(db, world) -> tuple[str, str]:
    """Building A with last month's and this month's charges, and one payment on unit 1."""
    a = world["a"]
    current = period_of(local_today())
    previous = common.shift_period(current, -1)
    charges.create_monthly_charges(db, a.id, previous)
    charges.create_monthly_charges(db, a.id, current)
    common.write_lock(db)
    payments.record_payment(db, building_id=a.id, unit_id=units_of(db, a)[0].id, amount_agorot=50_000, method="cheque", source="manual")
    db.commit()
    return previous, current


def test_admin_adds_a_unit_with_its_owner_and_the_unit_is_not_charged_for_the_current_month(client, db, world):
    a = world["a"]
    _previous, current = charged_building(db, world)
    before = ledger_snapshot(db, a.id)
    page = get(client, world["admin"], f"/dashboard/{a.id}/setup/units")
    assert page.status_code == 200 and "הוספת דירה" in page.text and 'dir="rtl"' in page.text
    form = {"number": "4א", "floor": "2", "area_sqm": "71.5", "monthly_fee": "410", "owner_name": "נועה ברק", "owner_phone": "052-7001122"}
    response = post(client, world["admin"], f"/dashboard/{a.id}/setup/units", form)
    assert "דירה 4א נוספה" in ok(response) and "החיוב החודשי הבא" in ok(response)
    fresh(db)
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == a.id, m.Unit.number == "4א"))
    assert (unit.floor, unit.area_sqm, unit.monthly_fee_agorot, unit.active) == (2, 71.5, 41_000, True)
    link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.unit_id == unit.id))
    assert link.role == m.UnitRole.OWNER and link.is_payer and link.person.phone_e164 == "+972527001122"
    assert db.get(m.Building, a.id).units_count == 4
    assert audit_rows(db, "create", entity="units", entity_id=unit.id)[0].actor == f"person:{world['admin'].person_id}"
    assert audit_rows(db, "unit_person_added", building_id=a.id) and audit_rows(db, "person_created", building_id=a.id)
    # nothing in the ledger moved, and the new unit joins the NEXT monthly run only
    after = ledger_snapshot(db, a.id)
    assert after["charges"] == before["charges"] and after["payments"] == before["payments"]
    created = charges.create_monthly_charges(db, a.id, common.shift_period(current, 1))
    assert sorted(c.amount_agorot for c in created) == [35_000, 35_000, 35_000, 41_000]


def test_unit_validation_no_duplicate_numbers_no_negative_amounts(client, db, world):
    a = world["a"]
    base = {"number": "9", "monthly_fee": "350", "owner_name": "בעלים חדש", "owner_phone": "050-9990001"}
    cases = [({"number": "2"}, "כבר רשומה דירה 2"), ({"number": " 2 "}, "כבר רשומה דירה 2"), ({"number": ""}, "חובה למלא: מספר הדירה"),
             ({"monthly_fee": "-350"}, "אינו יכול להיות שלילי"), ({"monthly_fee": "שלוש מאות"}, "הסכום אינו תקין"),
             ({"monthly_fee": "350000"}, "גבוה מדי"), ({"owner_phone": "12345"}, "אינו תקין"), ({"owner_name": ""}, "חובה למלא: שם הבעלים"),
             ({"area_sqm": "-80"}, "שטח הדירה"), ({"floor": "קרקע"}, "מספר שלם")]
    for change, expected in cases:
        assert expected in err(post(client, world["admin"], f"/dashboard/{a.id}/setup/units", {**base, **change})), change
    fresh(db)
    assert len(units_of(db, a)) == 3 and db.scalar(select(func.count()).select_from(m.Person).where(m.Person.full_name == "בעלים חדש")) == 0
    # the same number in ANOTHER building is fine
    assert "נוספה" in ok(post(client, world["admin"], f"/dashboard/{world['b'].id}/setup/units", {**base, "number": "44"}))
    assert "נוספה" in ok(post(client, world["admin"], f"/dashboard/{a.id}/setup/units", {**base, "number": "44", "owner_phone": ""}))


def test_who_may_change_what_on_a_unit(client, db, world):
    a, b = world["a"], world["b"]
    unit, unit_b = units_of(db, a)[0], units_of(db, b)[0]
    base = f"/dashboard/{a.id}/setup"
    new_unit = {"number": "77", "monthly_fee": "350", "owner_name": "מישהו"}
    # adding and deactivating: the admin only
    for user in (world["chair"], world["member"]):
        assert post(client, user, f"{base}/units", new_unit).status_code == 403
        assert post(client, user, f"{base}/units/{unit.id}/deactivate", {"confirm": "1", "reason": "x"}).status_code == 403
        assert post(client, user, f"{base}/units/{unit.id}/reactivate").status_code == 403
    # the monthly fee: an approver, not a member without the right
    assert post(client, world["member"], f"{base}/units/{unit.id}/fee", {"monthly_fee": "500"}).status_code == 403
    assert "שמור לחבר נציגות שרשאי לאשר" in get(client, world["member"], f"{base}/units/{unit.id}").text
    assert "שונה מ-350.00 ₪ ל-380.00 ₪" in ok(post(client, world["chair"], f"{base}/units/{unit.id}/fee", {"monthly_fee": "380"}))
    # floor and notes: any committee member; number and area stay as they were for a non-admin
    saved = post(client, world["member"], f"{base}/units/{unit.id}", {"floor": "3", "notes": "דירת גג", "number": "99", "area_sqm": "200"})
    assert "נשמרו" in ok(saved)
    fresh(db)
    unit = db.get(m.Unit, unit.id)
    assert (unit.floor, unit.notes, unit.number, unit.area_sqm) == (3, "דירת גג", "1", 80.0)
    assert "כבר רשומה דירה 2" in err(post(client, world["admin"], f"{base}/units/{unit.id}", {"number": "2", "floor": "3"}))
    assert "נשמרו" in ok(post(client, world["admin"], f"{base}/units/{unit.id}", {"number": "1א", "floor": "3", "area_sqm": "82.5"}))
    fresh(db)
    assert (db.get(m.Unit, unit.id).number, db.get(m.Unit, unit.id).area_sqm) == ("1א", 82.5)
    update = audit_rows(db, "update", entity="units", entity_id=unit.id)[-1]
    assert update.before_json["number"] == "1" and update.after_json["number"] == "1א"
    # another building: 403 for its committee and for an apartment owner; a unit of B through A's address: 404
    for user in (world["committee_b"], world["owner"]):
        assert get(client, user, f"{base}/units").status_code == 403 and get(client, user, f"{base}/units/{unit.id}").status_code == 403
        for tail in ("", "/fee", "/deactivate", "/reactivate", "/people", "/tenant-swap", "/payer"):
            assert post(client, user, f"{base}/units/{unit.id}{tail}", {"monthly_fee": "1", "floor": "9"}).status_code == 403, tail
    assert get(client, world["chair"], f"{base}/units/{unit_b.id}").status_code == 404
    assert post(client, world["chair"], f"{base}/units/{unit_b.id}/fee", {"monthly_fee": "1"}).status_code == 404
    assert post(client, world["chair"], f"{base}/units/{unit_b.id}", {"floor": "9"}).status_code == 404
    fresh(db)
    assert db.get(m.Unit, unit_b.id).monthly_fee_agorot == 35_000 and db.get(m.Unit, unit_b.id).floor == 1
    assert client.post(f"{base}/units/{unit.id}/fee", data={"monthly_fee": "1"}).status_code == 401


def test_monthly_fee_change_reaches_future_charges_only_and_never_rewrites_the_ledger(client, db, world):
    a = world["a"]
    previous, current = charged_building(db, world)
    unit = units_of(db, a)[1]
    before = ledger_snapshot(db, a.id)
    statement_before = [(line.date, line.description, line.debit_agorot, line.credit_agorot, line.balance_agorot)
                        for line in ledger.unit_statement(db, unit.id).lines]
    assert payments.unit_balance(db, unit.id) == 70_000

    page = get(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}").text
    assert "כבר נוצר ואינו משתנה" in page and "חיובים קודמים אינם משתנים לעולם" in page
    message = ok(post(client, world["chair"], f"/dashboard/{a.id}/setup/units/{unit.id}/fee",
                      {"monthly_fee": "420.50", "reason": "החלטת אסיפה 1.12"}))
    assert "350.00 ₪ ל-420.50 ₪" in message and "החיוב של החודש הנוכחי כבר נוצר ואינו משתנה" in message and "חיובים קודמים לא שונו" in message

    after = ledger_snapshot(db, a.id)
    assert after == before                                                    # not one money row changed, to the agora
    assert db.get(m.Unit, unit.id).monthly_fee_agorot == 42_050
    assert [(line.date, line.description, line.debit_agorot, line.credit_agorot, line.balance_agorot)
            for line in ledger.unit_statement(db, unit.id).lines] == statement_before
    assert [c.amount_agorot for c in db.scalars(select(m.Charge).where(m.Charge.unit_id == unit.id, m.Charge.period.in_([previous, current])))] \
        == [35_000, 35_000]
    # running this month's job again creates nothing; next month uses the new amount for this unit only
    assert charges.create_monthly_charges(db, a.id, current) == []
    created = charges.create_monthly_charges(db, a.id, common.shift_period(current, 1))
    assert {c.unit_id: c.amount_agorot for c in created} == {units_of(db, a)[0].id: 35_000, unit.id: 42_050, units_of(db, a)[2].id: 35_000}
    db.rollback()

    record = audit_rows(db, "unit_fee_changed", entity_id=unit.id)
    assert len(record) == 1 and record[0].actor == f"person:{world['chair'].person_id}" and record[0].building_id == a.id
    assert record[0].before_json == {"monthly_fee_agorot": 35_000} and record[0].after_json["monthly_fee_agorot"] == 42_050
    assert record[0].after_json["reason"] == "החלטת אסיפה 1.12"
    row = audit_rows(db, "update", entity="units", entity_id=unit.id)[-1]
    assert row.before_json == {"monthly_fee_agorot": 35_000} and row.after_json == {"monthly_fee_agorot": 42_050}

    target = f"/dashboard/{a.id}/setup/units/{unit.id}/fee"
    for amount, expected in (("-10", "אינו יכול להיות שלילי"), ("", "חובה למלא"), ("420.50", "זה כבר התשלום החודשי"), ("9999999", "גבוה מדי")):
        assert expected in err(post(client, world["chair"], target, {"monthly_fee": amount})), amount
    assert ledger_snapshot(db, a.id) == before and db.get(m.Unit, unit.id).monthly_fee_agorot == 42_050


def test_fee_of_a_unit_cannot_be_typed_in_a_building_charged_by_area(client, db, world):
    a = world["a"]
    a.fee_method, a.monthly_budget_agorot = m.FeeMethod.BY_AREA, 120_000
    db.commit()
    unit = units_of(db, a)[0]
    assert "מחויב לפי שטח" in err(post(client, world["admin"], f"/dashboard/{a.id}/setup/units/{unit.id}/fee", {"monthly_fee": "500"}))
    assert "מחושב מהתקציב החודשי" in get(client, world["admin"], f"/dashboard/{a.id}/setup/units/{unit.id}").text
    assert "חובה למלא: שטח" in err(post(client, world["admin"], f"/dashboard/{a.id}/setup/units", {"number": "8", "owner_name": "א ב"}))


def test_unit_is_taken_out_of_use_only_when_settled_and_then_gets_no_charges(client, db, world):
    a = world["a"]
    _previous, current = charged_building(db, world)
    unit = units_of(db, a)[2]
    target = f"/dashboard/{a.id}/setup/units/{unit.id}"
    assert "חוב פתוח של 700.00 ₪" in err(post(client, world["admin"], target + "/deactivate", {"confirm": "1", "reason": "אוחדה עם דירה 2"}))
    assert "יתרה פתוחה" in get(client, world["admin"], target).text
    fresh(db)
    common.write_lock(db)
    payments.record_payment(db, building_id=a.id, unit_id=unit.id, amount_agorot=70_000, method="bank_transfer", source="manual")
    recurring.register_mandate(db, unit.id, None, "mocktok_unit3")
    db.commit()
    assert "תיבת האישור" in err(post(client, world["admin"], target + "/deactivate", {"reason": "אוחדה"}))
    assert "חובה למלא" in err(post(client, world["admin"], target + "/deactivate", {"confirm": "1", "reason": ""}))
    before = ledger_snapshot(db, a.id)
    message = ok(post(client, world["admin"], target + "/deactivate", {"confirm": "1", "reason": "אוחדה עם דירה 2"}))
    assert "הוצאה משימוש" in message and "החיוב הקבוע בכרטיס האשראי של הדירה בוטל" in message and "דירות בשימוש בבניין: 2" in message
    assert ledger_snapshot(db, a.id) == before                                # the history stays as it was
    unit = db.get(m.Unit, unit.id)
    assert unit.active is False and db.get(m.Building, a.id).units_count == 2 and recurring.active_mandate(db, unit.id) is None
    assert audit_rows(db, "unit_deactivated", entity_id=unit.id)[0].after_json["reason"] == "אוחדה עם דירה 2"
    assert audit_rows(db, "mandate_cancelled", building_id=a.id)
    # future charges skip the unit, special charges too, and the management fee counts two units
    created = charges.create_monthly_charges(db, a.id, common.shift_period(current, 1))
    assert unit.id not in {c.unit_id for c in created} and len(created) == 2
    special = charges.create_special_charges(db, a.id, common.shift_period(current, 1), "תיקון גג", per_unit_agorot=10_000)
    assert unit.id not in {c.unit_id for c in special} and len(special) == 2
    assert company_billing.units_count(db, db.get(m.Building, a.id)) == 2
    db.rollback()
    listing = get(client, world["admin"], f"/dashboard/{a.id}/setup/units").text
    assert "לא בשימוש" in listing and get(client, world["chair"], f"/dashboard/{a.id}/units/{unit.id}").status_code == 200
    assert "הדירה אינה בשימוש" in err(post(client, world["admin"], target + "/fee", {"monthly_fee": "10"}))
    assert "כבר אינה בשימוש" in err(post(client, world["admin"], target + "/deactivate", {"confirm": "1", "reason": "שוב"}))
    assert "חזרה לשימוש" in ok(post(client, world["admin"], target + "/reactivate"))
    fresh(db)
    assert db.get(m.Unit, unit.id).active is True and db.get(m.Building, a.id).units_count == 3
    assert audit_rows(db, "unit_reactivated", entity_id=unit.id)
    assert len(charges.create_monthly_charges(db, a.id, common.shift_period(current, 1))) == 3


def test_units_list_is_paged(client, db, world):
    a = world["a"]
    for number in range(10, 45):
        db.add(m.Unit(building_id=a.id, number=str(number), monthly_fee_agorot=10_000))
    db.commit()
    first = get(client, world["chair"], f"/dashboard/{a.id}/setup/units").text
    assert "1 עד 30 מתוך 38 דירות" in first and "דף 1 מתוך 2" in first and "setup/units?page=2" in first and "דירה 44" not in first
    second = get(client, world["chair"], f"/dashboard/{a.id}/setup/units?page=2").text
    assert "31 עד 38 מתוך 38" in second and "דירה 44" in second and "דירה 10<" not in second
    assert get(client, world["chair"], f"/dashboard/{a.id}/setup/units?page=99").status_code == 200
