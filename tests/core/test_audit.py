"""Acceptance criterion 7: every change to a financial record creates an audit_log row."""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from app.core import audit
from app.core import models as m
from tests.conftest import auth_headers, fresh, make_building

# Tables that hold money or legally binding records. All must be audited.
EXPECTED_FINANCIAL_TABLES = {
    "charges", "payments", "payment_allocations", "recurring_mandates", "receipts", "bank_transactions",
    "expenses", "payment_batches", "debt_cases", "debt_actions", "payment_plans", "company_invoices",
}


def build(db, table: str):
    """Create one valid row of the given financial table; returns (object, field to change, new value)."""
    building = make_building(db, f"ביקורת {table}", units=1)
    unit = building.units[0]
    person_id = unit.unit_persons[0].person_id

    def charge():
        return m.Charge(building_id=building.id, unit_id=unit.id, period="2027-01", amount_agorot=35_000, due_date=date(2027, 1, 10))

    def payment():
        return m.Payment(building_id=building.id, unit_id=unit.id, amount_agorot=35_000, method="card", source="manual")

    def debt_case():
        return m.DebtCase(building_id=building.id, unit_id=unit.id, total_agorot=70_000)

    def saved(obj):
        db.add(obj)
        db.flush()
        return obj

    makers = {
        "charges": lambda: (charge(), "status", "paid"),
        "payments": lambda: (payment(), "amount_agorot", 30_000),
        "payment_allocations": lambda: (m.PaymentAllocation(payment_id=saved(payment()).id, charge_id=saved(charge()).id,
                                                            amount_agorot=35_000), "amount_agorot", 10_000),
        "recurring_mandates": lambda: (m.RecurringMandate(unit_id=unit.id, person_id=person_id, provider_token="mocktok_secret"),
                                       "status", "cancelled"),
        "receipts": lambda: (m.Receipt(building_id=building.id, number=1, payment_id=saved(payment()).id), "file_path", "r/1.pdf"),
        "bank_transactions": lambda: (m.BankTransaction(building_id=building.id, value_date=date(2027, 1, 3), amount_agorot=35_000),
                                      "match_status", "manual"),
        "expenses": lambda: (m.Expense(building_id=building.id, category="ניקיון", amount_agorot=180_000), "status", "approved"),
        "payment_batches": lambda: (m.PaymentBatch(building_id=building.id, total_agorot=180_000, items_json=[]), "status", "executed"),
        "debt_cases": lambda: (debt_case(), "stage", "reminder2"),
        "debt_actions": lambda: (m.DebtAction(debt_case_id=saved(debt_case()).id, stage="reminder1"), "delivery_proof", "delivered"),
        "payment_plans": lambda: (m.PaymentPlan(debt_case_id=saved(debt_case()).id, installments_json=[{"due": "2027-02-01", "amount_agorot": 35_000}]),
                                  "status", "broken"),
        "company_invoices": lambda: (m.CompanyInvoice(building_id=building.id, period="2027-01", amount_agorot=59_000, vat_agorot=9_000),
                                     "provider_doc_id", "inv-1"),
        "buildings": lambda: (building, "fee_per_unit_agorot", 4_100),
        "units": lambda: (unit, "monthly_fee_agorot", 36_000),
        "agreements": lambda: (m.Agreement(building_id=building.id, type="management", version="1.0"), "version", "1.1"),
        "documents": lambda: (m.Document(building_id=building.id, doc_type="other", file_path="x/y.pdf"), "title", "כותרת"),
    }
    return makers[table]()


def audit_rows(db, table: str, entity_id: int) -> list[m.AuditLog]:
    return list(db.scalars(select(m.AuditLog).where(m.AuditLog.entity == table, m.AuditLog.entity_id == entity_id)
                           .order_by(m.AuditLog.id)))


def test_all_financial_tables_are_audited():
    audited = {model.__tablename__ for model in m.FINANCIAL_MODELS}
    assert EXPECTED_FINANCIAL_TABLES <= audited, EXPECTED_FINANCIAL_TABLES - audited


@pytest.mark.parametrize("table", sorted(model.__tablename__ for model in m.FINANCIAL_MODELS))
def test_create_update_delete_each_write_an_audit_row(db, table):
    obj, field, new_value = build(db, table)
    with audit.actor("person:42", ip="10.0.0.9"):
        db.add(obj)
        db.commit()
        entity_id = obj.id
        rows = audit_rows(db, table, entity_id)
        assert [r.action for r in rows][-1:] == ["create"] or table in ("buildings", "units")
        old_value = getattr(obj, field)
        setattr(obj, field, new_value)
        db.commit()
        update = audit_rows(db, table, entity_id)[-1]
        assert update.action == "update" and update.actor == "person:42" and update.ip == "10.0.0.9"
        assert set(update.after_json) == {field}, "an update records exactly the changed fields"
        assert update.before_json[field] == getattr(old_value, "value", old_value)
        assert update.after_json[field] == getattr(getattr(obj, field), "value", new_value)
        assert update.at is not None

        count_before = len(audit_rows(db, table, entity_id))
        db.commit()                                     # nothing changed -> no new row
        assert len(audit_rows(db, table, entity_id)) == count_before

        if table not in ("buildings", "units"):         # rows with children are not deleted here
            db.delete(obj)
            db.commit()
            last = audit_rows(db, table, entity_id)[-1]
            assert last.action == "delete" and last.after_json is None and last.before_json["id"] == entity_id


def test_create_row_holds_full_snapshot_and_building(db):
    obj, _, _ = build(db, "charges")
    db.add(obj)
    db.commit()
    row = audit_rows(db, "charges", obj.id)[0]
    assert row.action == "create" and row.before_json is None and row.actor == "system"
    assert row.after_json["amount_agorot"] == 35_000 and row.after_json["status"] == "open"
    assert row.after_json["due_date"] == "2027-01-10" and row.building_id == obj.building_id


def test_rolled_back_change_leaves_no_audit_row(db):
    obj, _, _ = build(db, "expenses")
    db.commit()
    before = db.scalar(select(func.count()).select_from(m.AuditLog))
    db.add(obj)
    db.flush()
    db.rollback()
    assert db.scalar(select(func.count()).select_from(m.AuditLog)) == before


def test_card_token_is_never_written_to_the_audit_log(db):
    obj, _, _ = build(db, "recurring_mandates")
    db.add(obj)
    db.commit()
    obj.provider_token = "mocktok_other"
    db.commit()
    rows = audit_rows(db, "recurring_mandates", obj.id)
    assert len(rows) == 2
    assert "mocktok" not in str([(r.before_json, r.after_json) for r in rows])


def test_webhook_payment_and_request_actor_are_audited(client, db, two_buildings):
    a = two_buildings["a"]
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == a.id))
    payload = {"provider_payment_id": "aud-1", "unit_ref": f"{a.id}:{unit.id}", "amount_agorot": 35_000,
               "fee_agorot": 610, "method": "card", "status": "succeeded"}
    payment_id = client.post("/webhooks/payments", json=payload).json()["payment_id"]
    fresh(db)
    row = audit_rows(db, "payments", payment_id)[0]
    assert row.action == "create" and row.actor == "provider:payments" and row.building_id == a.id

    user = two_buildings["committee_a"]
    response = client.post(f"/api/buildings/{a.id}/documents", headers=auth_headers(user),
                           files={"file": ("a.pdf", b"%PDF", "application/pdf")}, data={"doc_type": "other"})
    fresh(db)
    row = audit_rows(db, "documents", response.json()["id"])[0]
    assert row.actor == f"person:{user.person_id}" and row.ip == "testclient"
