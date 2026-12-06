"""Actions of the committee and owner screens: each one calls the existing function of
packages 3-5, checks that the record belongs to the building in the path, and says in
words why an approval is not available."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.agent import handoff
from app.billing import charges, expenses
from app.core import models as m
from app.core import scheduler, timeutil
from app.dashboard import alerts
from tests.billing.conftest import local, make_billing_building, make_vendors, unit_by_number
from tests.conftest import REPO, auth_headers, fresh, make_building, make_user
from tests.dashboard.conftest import HTML, flash_of, login, post

NOW = local(2026, 12, 20, 11)


@pytest.fixture
def world(db):
    """A 6-unit building in December 2026 with November and December charges. Unit 1's
    owner is the chair (approver, signatory), unit 5's owner the treasurer; a third member
    has no approval right. Plus a second building and an admin."""
    timeutil.set_clock(lambda: NOW)
    building = make_billing_building(db, units=6, start=date(2026, 9, 1))
    for period, when in (("2026-11", local(2026, 10, 25)), ("2026-12", local(2026, 11, 25))):
        with timeutil.frozen_time(when):
            charges.create_monthly_charges(db, building.id, period)
    members = list(db.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id).order_by(m.CommitteeMember.id)))
    chair, treasurer = members[0], members[1]
    treasurer.is_bank_signatory = False
    plain = unit_by_number(db, building, 3).unit_persons[0].person
    db.add(m.CommitteeMember(building_id=building.id, person_id=plain.id, role="member", can_approve=False))
    users = {name: m.User(person_id=person_id, role="committee") for name, person_id in
             (("chair", chair.person_id), ("treasurer", treasurer.person_id), ("plain", plain.id))}
    db.add_all(users.values())
    other = make_building(db, "אחר")
    admin = make_user(db, "admin", None, "מנהל")
    vendors = make_vendors(db)
    for vendor in vendors.values():
        db.add(m.BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=vendor.trade, is_default=True))
    db.commit()
    return {"building": building, "other": other, "admin": admin, "vendors": vendors, **users,
            "base": f"/dashboard/{building.id}"}


def phone_of(user: m.User) -> str:
    return "0" + user.person.phone_e164[4:]


# ---- bank statement, reminder, payment list ----------------------------------------------------
def test_statement_reminder_upload_and_manual_identification(client, db, world):
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    assert "תזכורת: דף בנק" in client.get(base, headers=HTML).text and "עוד לא הועלה דף בנק" in client.get(base, headers=HTML).text
    admin_view = client.get("/admin", headers={**auth_headers(world["admin"]), **HTML})
    assert admin_view.status_code == 200 and "לא הועלה אף פעם" in admin_view.text

    csv = ("תאריך,תיאור,אסמכתא,חובה,זכות,יתרה\n"
           "15/12/2026,העברה ממישהו לא ידוע,7001,,350.00,10350.00\n"
           "16/12/2026,עמלת פעולה,7002,5.90,,10344.10\n").encode()
    bad = post(client, f"{base}/bank/upload", files={"file": ("statement.pdf", b"%PDF", "application/pdf")})
    assert "bad: " in flash_of(client, bad)
    done = post(client, f"{base}/bank/upload", files={"file": ("statement.csv", csv, "text/csv")})
    message = flash_of(client, done)
    assert message.startswith("good: דף הבנק נקלט: 2 תנועות חדשות"), message
    assert "תזכורת: דף בנק" not in client.get(base, headers=HTML).text, "uploaded today: no reminder"
    fresh(db)
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "bank_statement_imported")) is not None

    # the transfer nobody could identify waits in the queue; the committee assigns it to a unit
    queue = [t for t in db.scalars(select(m.BankTransaction).where(m.BankTransaction.match_status == "unmatched"))]
    assert [t.amount_agorot for t in queue] == [35_000]
    page = client.get(f"{base}/bank", headers=HTML).text
    assert "העברה ממישהו לא ידוע" in page and "שיוך לדירה" in page
    unit = unit_by_number(db, building, 4)
    done = post(client, f"{base}/bank/transactions/{queue[0].id}/match-unit", {"unit_id": unit.id})
    assert flash_of(client, done).startswith("good: ההעברה שויכה לדירה 4")
    fresh(db)
    payment = db.scalar(select(m.Payment).where(m.Payment.unit_id == unit.id))
    assert payment.amount_agorot == 35_000 and payment.receipt_id is not None
    assert db.get(m.BankTransaction, queue[0].id).match_status == m.BankMatchStatus.MANUAL
    # a unit of another building cannot be used
    other_unit = db.scalar(select(m.Unit).where(m.Unit.building_id == world["other"].id))
    line = m.BankTransaction(building_id=building.id, value_date=date(2026, 12, 17), amount_agorot=100, description="x")
    db.add(line)
    db.commit()
    assert post(client, f"{base}/bank/transactions/{line.id}/match-unit", {"unit_id": other_unit.id}).status_code == 404

    # eight days later the reminder is back, with the number of days
    later = NOW + timedelta(days=8)
    timeutil.set_clock(lambda: later)
    login(client, phone_of(world["chair"]))
    assert "עברו 8 ימים מאז שהועלה דף בנק" in client.get(base, headers=HTML).text
    assert alerts.statement_status(db, building.id)["reminder"] is True


def test_payment_list_is_created_from_the_screen_and_only_a_signatory_marks_it_done(client, db, world):
    building, base = world["building"], world["base"]
    expense = expenses.record_expense(db, building.id, category="גינון", amount_agorot=60_000,
                                      vendor_id=world["vendors"]["gardening"].id, invoice_number="G-9")
    no_invoice = expenses.record_expense(db, building.id, category="שונות", amount_agorot=5_000)
    db.commit()

    login(client, phone_of(world["treasurer"]))                    # may approve, is not a bank signatory
    assert flash_of(client, post(client, f"{base}/payment-batches")).startswith("bad: אין הוצאות מאושרות")
    for row in (expense, no_invoice):
        assert flash_of(client, post(client, f"{base}/expenses/{row.id}/approve")).startswith("good: ההוצאה אושרה")
    created = post(client, f"{base}/payment-batches")
    assert flash_of(client, created).startswith("good: רשימת התשלומים נוצרה")
    fresh(db)
    batch = db.scalar(select(m.PaymentBatch))
    assert batch.total_agorot == 60_000 and [i["expense_id"] for i in batch.items_json] == [expense.id], "no invoice, not in the list"
    assert db.get(m.Expense, expense.id).status == m.ExpenseStatus.IN_PAYMENT_BATCH
    page = client.get(f"{base}/payment-batches", headers=HTML).text
    assert "רק מורשה חתימה בחשבון הבנק" in page and "ביצעתי את כל ההעברות" not in page and "בלי חשבונית" in page
    refused = post(client, f"{base}/payment-batches/{batch.id}/executed")
    assert "מורשה חתימה" in flash_of(client, refused)
    fresh(db)
    assert db.get(m.PaymentBatch, batch.id).status == m.PaymentBatchStatus.SENT_TO_COMMITTEE

    login(client, phone_of(world["chair"]))                        # a signatory
    assert "ביצעתי את כל ההעברות" in client.get(f"{base}/payment-batches", headers=HTML).text
    assert flash_of(client, post(client, f"{base}/payment-batches/{batch.id}/executed")).startswith("good: ")
    fresh(db)
    assert db.get(m.PaymentBatch, batch.id).status == m.PaymentBatchStatus.EXECUTED
    assert db.get(m.Expense, expense.id).status == m.ExpenseStatus.PAID


# ---- approvals: who may, and why not --------------------------------------------------------------
def test_expense_approval_is_refused_with_a_reason_for_admin_and_for_a_member_without_the_right(client, db, world):
    building, base = world["building"], world["base"]
    expense = expenses.record_expense(db, building.id, category="חשמל", amount_agorot=30_000, invoice_number="E-1")
    db.commit()
    for who, reason in (("plain", "אין לך הרשאת אישור"), ("admin", "מנהל החברה אינו מאשר בשם הנציגות")):
        login(client, phone_of(world[who]))
        page = client.get(f"{base}/expenses", headers=HTML).text
        assert "האישור אינו זמין לך" in page and reason in page and "אישור ההוצאה</button>" not in page, who
        refused = post(client, f"{base}/expenses/{expense.id}/approve", token_from=f"{base}/expenses")
        assert reason in flash_of(client, refused), who
        fresh(db)
        assert db.get(m.Expense, expense.id).status == m.ExpenseStatus.PENDING_APPROVAL
    login(client, phone_of(world["chair"]))
    assert "אישור ההוצאה</button>" in client.get(f"{base}/expenses", headers=HTML).text
    assert flash_of(client, post(client, f"{base}/expenses/{expense.id}/approve")).startswith("good: ")
    fresh(db)
    approved = db.get(m.Expense, expense.id)
    assert approved.status == m.ExpenseStatus.APPROVED and approved.approved_by_person_id == world["chair"].person_id
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "expense_approved")).actor == f"person:{world['chair'].person_id}"


def test_payment_plan_cannot_be_approved_for_ones_own_unit(client, db, world):
    building, base = world["building"], world["base"]
    own_unit, other_unit = unit_by_number(db, building, 1), unit_by_number(db, building, 2)      # unit 1 is the chair's
    cases = {}
    for unit in (own_unit, other_unit):
        case = m.DebtCase(building_id=building.id, unit_id=unit.id, opened_at=local(2026, 11, 11), stage="personal",
                          total_agorot=70_000)
        db.add(case)
        cases[unit.id] = case
    db.commit()
    login(client, phone_of(world["chair"]))
    page = client.get(f"{base}/debtors", headers=HTML).text
    assert page.count("זו דירה שלך, ולכן אינך יכול/ה לאשר בעניינה") == 1 and page.count("אישור ההסדר</button>") == 1
    assert "חסוי" in page
    first = (NOW + timedelta(days=5)).date().isoformat()
    refused = post(client, f"{base}/debtors/{cases[own_unit.id].id}/plan", {"installments": 2, "first_date": first})
    assert "דירה שלך" in flash_of(client, refused)
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.PaymentPlan)) == 0

    done = post(client, f"{base}/debtors/{cases[other_unit.id].id}/plan", {"installments": 3, "first_date": first})
    assert flash_of(client, done).startswith("good: הסדר התשלומים נרשם")
    fresh(db)
    plan = db.scalar(select(m.PaymentPlan))
    assert plan.approved_by_person_id == world["chair"].person_id and plan.debt_case_id == cases[other_unit.id].id
    assert sum(i["amount_agorot"] for i in plan.installments_json) == 70_000 and len(plan.installments_json) == 3
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "payment_plan_approved")) is not None
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "debtor_list_viewed")) is not None, "viewing the list is logged"
    # a note of a personal call goes to the case
    assert flash_of(client, post(client, f"{base}/debtors/{cases[other_unit.id].id}/contact", {"note": "שוחחנו, ישלם"})).startswith("good")


def test_records_of_another_building_are_not_reachable_through_the_own_building(client, db, world):
    other, base = world["other"], world["base"]
    unit_b = db.scalar(select(m.Unit).where(m.Unit.building_id == other.id))
    expense_b = m.Expense(building_id=other.id, category="x", amount_agorot=100, invoice_number="1")
    ticket_b = m.Ticket(building_id=other.id, category="plumbing", description="תקלה אצל אחרים")
    case_b = m.DebtCase(building_id=other.id, unit_id=unit_b.id, stage="warning_letter", total_agorot=100)
    db.add_all([expense_b, ticket_b, case_b])
    db.flush()
    action_b = m.DebtAction(debt_case_id=case_b.id, stage="warning_letter", document_file_path="x.pdf")
    batch_b = m.PaymentBatch(building_id=other.id, total_agorot=100, items_json=[])
    charge_b = m.Charge(building_id=other.id, unit_id=unit_b.id, period="2026-12", amount_agorot=100)
    db.add_all([action_b, batch_b, charge_b])
    db.commit()
    login(client, phone_of(world["chair"]))
    for path in (f"/units/{unit_b.id}", f"/units/{unit_b.id}/statement.pdf", f"/tickets/{ticket_b.id}",
                 f"/expenses/{expense_b.id}/invoice", f"/debtors/actions/{action_b.id}/document"):
        assert client.get(base + path, headers=HTML).status_code == 404, path
    for path, data in ((f"/expenses/{expense_b.id}/approve", {}), (f"/debtors/letters/{action_b.id}/approve", {}),
                       (f"/debtors/{case_b.id}/plan", {"installments": 1, "first_date": "2027-01-01"}),
                       (f"/debtors/{case_b.id}/claim-file", {}), (f"/payment-batches/{batch_b.id}/executed", {}),
                       (f"/billing/charges/{charge_b.id}/cancel", {"reason": "x"}), (f"/tickets/{ticket_b.id}/cancel", {"reason": "x"}),
                       ("/billing/payments", {"unit_id": unit_b.id, "amount": "10", "method": "cheque"})):
        assert post(client, base + path, data, token_from=base).status_code == 404, path
    fresh(db)
    assert db.get(m.Expense, expense_b.id).status == m.ExpenseStatus.PENDING_APPROVAL
    assert db.get(m.Ticket, ticket_b.id).status == m.TicketStatus.NEW and db.scalar(select(m.Payment.id)) is None


# ---- tickets, billing, documents -------------------------------------------------------------------
def test_open_a_ticket_record_a_payment_and_upload_a_document_from_the_screens(client, db, world):
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    opened = post(client, f"{base}/tickets", {"category": "gardening", "urgency": "normal", "location": "גינה",
                                              "description": "ענף שבור בעץ ליד הכניסה"})
    assert flash_of(client, opened).startswith("good: קריאה מספר")
    fresh(db)
    ticket = db.scalar(select(m.Ticket).where(m.Ticket.building_id == building.id))
    assert ticket.reporter_person_id == world["chair"].person_id and ticket.status != m.TicketStatus.NEW, "intake ran"
    page = client.get(f"{base}/tickets/{ticket.id}", headers=HTML).text
    assert "ציר הזמן" in page and "הקריאה נפתחה" in page and "ענף שבור" in page
    assert flash_of(client, post(client, f"{base}/tickets/{ticket.id}/cancel", {"reason": "טופל בידי דייר"})).startswith("good")
    fresh(db)
    assert db.get(m.Ticket, ticket.id).status == m.TicketStatus.CANCELLED

    unit = unit_by_number(db, building, 2)
    paid = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": "700", "method": "cheque"})
    assert flash_of(client, paid).startswith("good: התשלום נרשם לדירה 2")
    fresh(db)
    payment = db.scalar(select(m.Payment).where(m.Payment.unit_id == unit.id))
    assert payment.source == m.PaymentSource.MANUAL and payment.method == m.PaymentMethod.CHEQUE and payment.receipt_id
    statement = client.get(f"{base}/units/{unit.id}", headers=HTML).text
    assert "700.00" in statement and "קבלה 1" in statement and "מאוזן" in statement
    receipt = client.get(f"{base}/receipts/{payment.receipt_id}.pdf")
    assert receipt.status_code == 200 and receipt.content[:5] == b"%PDF-"
    reversed_ = post(client, f"{base}/billing/payments/{payment.id}/reverse", {"reason": "הצ'ק חזר"})
    assert flash_of(client, reversed_).startswith("good: התשלום בוטל")
    # without the assembly's decision the form is refused and drawn again, open, with the reason (tests/dashboard/test_nd_rest.py)
    unconfirmed = post(client, f"{base}/billing/special-charge", {"description": "גג", "per_unit": "100", "period": "2026-12"})
    assert unconfirmed.status_code == 422 and "חיוב מיוחד דורש החלטת אסיפה כללית." in unconfirmed.text
    special = post(client, f"{base}/billing/special-charge", {"description": "תיקון גג", "per_unit": "100", "period": "2026-12", "confirm": "yes"})
    assert flash_of(client, special).startswith("good: נוצר חיוב מיוחד ל-6 דירות")

    uploaded = post(client, f"{base}/documents", {"doc_type": "land_registry_extract", "title": "נסח טאבו"},
                    files={"file": ("nesach.pdf", b"%PDF-1.4 nesach", "application/pdf")})
    assert flash_of(client, uploaded) == "good: המסמך נשמר."
    fresh(db)
    doc = db.scalar(select(m.Document))
    assert doc.uploaded_by_person_id == world["chair"].person_id
    assert client.get(f"{base}/documents/{doc.id}/file").content == b"%PDF-1.4 nesach"
    assert "נסח טאבו" in client.get(f"{base}/documents", headers=HTML).text
    for path in ("/vendors", "/reports", "/export", "/billing?period=2026-11"):
        assert client.get(base + path, headers=HTML).status_code == 200, path


# ---- the owner's screens ------------------------------------------------------------------------------
def test_admin_sees_failed_jobs_and_blocked_ladder_steps_and_can_retry(client, db, world):
    building = world["building"]
    unit = unit_by_number(db, building, 6)
    ran = []

    def boom() -> None:
        raise RuntimeError("no network to the clearing company")

    with pytest.raises(RuntimeError):
        scheduler.run_once("vendor_license_expiry_watch", "vendor_license_expiry_watch:2026-W50", boom)
    from app.core import audit

    fresh(db)                                   # the job row was written by another session
    unit = unit_by_number(db, building, 6)
    audit.record(db, action="debt_ladder_error", entity="debt_cases",
                 after={"error": f"unit {unit.id}: MissingFieldsError: building_gush, building_helka"})
    db.add(m.MonthlyReport(building_id=building.id, period="2026-11", status="blocked", totals_json={"gaps": [{"text": "x"}]}))
    db.add(m.Outbox(to_phone="+972500000000", kind="text", payload_json={"body": "x"}, status="failed", attempts=5, last_error="boom"))
    db.commit()
    assert alerts.problem_count(db) == 4
    headers = {**auth_headers(world["admin"]), **HTML}
    page = client.get("/admin/jobs", headers=headers).text
    for expected in ("vendor_license_expiry_watch:2026-W50", "no network to the clearing company", "דירה 6", "building_gush",
                     "חסר נתון שהמכתב צריך", "נובמבר 2026", "anonymize_closed_buildings", "המתזמן כבוי"):
        assert expected in page, expected
    assert '<span class="count">4' in page, "the menu shows how many problems wait"
    # the committee of the building sees that a step was blocked, without the technical detail
    overview = client.get(world["base"], headers={**auth_headers(world["chair"]), **HTML}).text
    assert "שלב בטיפול בחייבים לא בוצע" in overview and "MissingFieldsError" not in overview

    job = db.scalar(select(m.Job).where(m.Job.status == m.JobStatus.FAILED))
    scheduler._handlers["vendor_license_expiry_watch"], original = (lambda session, now: ran.append(now)), scheduler._handlers["vendor_license_expiry_watch"]
    try:
        retried = client.post(f"/admin/jobs/{job.id}/retry", headers=headers, follow_redirects=False)
    finally:
        scheduler._handlers["vendor_license_expiry_watch"] = original
    assert retried.status_code == 303 and len(ran) == 1
    fresh(db)
    assert db.get(m.Job, job.id).status == m.JobStatus.DONE and len(alerts.failed_jobs(db)) == 0
    assert client.get("/admin/jobs", headers={**auth_headers(world["chair"]), **HTML}).status_code == 403


def test_handoff_queue_take_reply_inside_the_24_hour_window_and_resolve(client, db, world):
    building = world["building"]
    resident = unit_by_number(db, building, 4).unit_persons[0].person
    conversation = m.Conversation(person_id=resident.id, phone_e164=resident.phone_e164, building_id=building.id,
                                  handoff_status="pending", last_inbound_at=NOW - timedelta(hours=2),
                                  state_json={"handoff": {"opened_at": NOW.isoformat(), "reason": "resident_request",
                                                          "topic": "dispute", "summary": "מחלוקת על חיוב"}})
    db.add(conversation)
    db.flush()
    db.add(m.Message(conversation_id=conversation.id, direction="in", body="אני רוצה לדבר עם נציג", provider_message_id="h1"))
    db.commit()
    headers = {**auth_headers(world["admin"]), **HTML}
    queue = client.get("/admin/handoff", headers=headers).text
    assert resident.full_name in queue and "מחלוקת או סכסוך" in queue and "הדייר ביקש נציג" in queue
    page = client.get(f"/admin/handoff/{conversation.id}", headers=headers).text
    assert "אני רוצה לדבר עם נציג" in page and "שליחה בוואטסאפ" in page
    assert client.post(f"/admin/handoff/{conversation.id}/reply", data={"text": "שלום, כאן יוסי. בדקתי את החיוב."},
                       headers=headers, follow_redirects=False).status_code == 303
    fresh(db)
    assert db.get(m.Conversation, conversation.id).handoff_status == m.HandoffStatus.TAKEN
    sent = db.scalar(select(m.Outbox).where(m.Outbox.to_phone == resident.phone_e164))
    assert sent.payload_json["body"] == "שלום, כאן יוסי. בדקתי את החיוב." and sent.proactive is False
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "handoff_reply")) is not None

    # outside WhatsApp's 24-hour window a free reply is not sent, and the screen says why
    later = NOW + timedelta(hours=30)
    timeutil.set_clock(lambda: later)
    headers = {**auth_headers(world["admin"]), **HTML}
    assert "אי אפשר לענות כאן" in client.get(f"/admin/handoff/{conversation.id}", headers=headers).text
    before = db.scalar(select(func.count()).select_from(m.Outbox))
    client.post(f"/admin/handoff/{conversation.id}/reply", data={"text": "עוד משהו"}, headers=headers)
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Outbox)) == before
    assert client.post(f"/admin/handoff/{conversation.id}/resolve", data={"note": "טופל"}, headers=headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    assert db.get(m.Conversation, conversation.id).handoff_status == m.HandoffStatus.NONE and handoff.pending(db) == []


def test_admin_overview_costs_leads_vendors_and_building_import(client, db, world):
    building = world["building"]
    db.add_all([
        m.Outbox(to_phone="+972500000001", kind="template", payload_json={"template": "payment_request"}, status="sent",
                 building_id=building.id, proactive=True),
        m.Outbox(to_phone="+972500000001", kind="text", payload_json={"body": "תשובה"}, status="sent", building_id=building.id,
                 proactive=False),
        m.AuditLog(action="agent_reply", entity="conversations", building_id=building.id, actor="agent"),
        m.Lead(contact_name="רחל גבאי", phone="052-5550199", units_count=18, status="new", source="landing"),
    ])
    db.commit()
    headers = {**auth_headers(world["admin"]), **HTML}
    home = client.get("/admin", headers=headers).text
    assert "הדקל 12" in home and "אחר" in home and f"/dashboard/{building.id}" in home
    costs = client.get("/admin/costs", headers=headers).text
    assert "אומדן, לא חשבונית" in costs and "הדקל 12" in costs and "0.10 ₪" in costs and "0.15 ₪" in costs
    assert "רחל גבאי" in client.get("/admin/leads", headers=headers).text
    lead = db.scalar(select(m.Lead))
    assert client.post(f"/admin/leads/{lead.id}/status", data={"status": "contacted"}, headers=headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    assert db.get(m.Lead, lead.id).status == "contacted"
    vendors = client.get("/admin/vendors", headers=headers).text
    assert "מבריק שירותי ניקיון" in vendors and "הדקל 12" in vendors

    template = (REPO / "app" / "static" / "building-template.xlsx").read_bytes()
    result = client.post("/admin/buildings/import-file", headers=headers,
                         files={"file": ("building.xlsx", template, "application/vnd.ms-excel")}, follow_redirects=False)
    assert result.status_code in (303, 422)
    if result.status_code == 422:
        assert "הקובץ לא נקלט" in result.text and "שגיאות לתיקון" in result.text
