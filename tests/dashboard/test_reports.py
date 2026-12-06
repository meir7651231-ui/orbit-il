"""Month close, the two report versions, the six-monthly statement, the annual pack and
the full export (acceptance criteria 5, 9, 10; plan 4.7 and 4.8 step 4)."""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.billing import bank_import, charges, common, expenses, ledger, payments
from app.core import files, scheduler, timeutil
from app.core import models as m
from app.dashboard import reports
from tests.billing.conftest import local, make_billing_building, make_vendors, outbox_texts, unit_by_number
from tests.conftest import auth_headers, fresh, make_user
from tests.dashboard.conftest import has_text, pdf_links, pdf_text

NOW = local(2027, 3, 3, 9)                     # 3 March 2027: the day the month of February is closed


@pytest.fixture
def february(db):
    """A 6-unit building with one closed-looking month: February 2027 charges, five units
    paid (three by transfer that the bank shows, two in cash), one expense paid from the
    bank, and one bank line nobody identified."""
    timeutil.set_clock(lambda: NOW)
    building = make_billing_building(db, units=6, start=date(2026, 9, 1), opening_bank_balance_agorot=500_000)
    vendors = make_vendors(db)
    with timeutil.frozen_time(local(2027, 1, 25)):
        charges.create_monthly_charges(db, building.id, "2027-02")
    lines = []
    for number in (1, 2, 3, 4, 5):
        unit = unit_by_number(db, building, number)
        day = 3 + number
        payment = payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=35_000,
                                          method="bank_transfer", source="manual", received_at=local(2027, 2, day),
                                          send_receipt=False)
        lines.append(m.BankTransaction(building_id=building.id, value_date=date(2027, 2, day), amount_agorot=35_000,
                                       description=f"העברה דירה {number}", match_status="manual", matched_payment_id=payment.id))
    invoice = files.get_storage().save(files.building_key(building.id, "invoices", "cleaning-feb.pdf"), b"%PDF-1.4 cleaning invoice")
    expense = expenses.record_expense(db, building.id, category="ניקיון", amount_agorot=120_000, vendor_id=vendors["cleaning"].id,
                                      invoice_number="INV-77", invoice_file_path=invoice, invoice_date=date(2027, 2, 12))
    chair = db.scalar(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building.id))
    expenses.approve_expense(db, expense.id, chair.person_id)
    expenses.mark_expense_paid(db, expense.id, local(2027, 2, 15))
    lines.append(m.BankTransaction(building_id=building.id, value_date=date(2027, 2, 15), amount_agorot=-120_000,
                                   description="תשלום למבריק", match_status="manual", matched_expense_id=expense.id))
    stray = m.BankTransaction(building_id=building.id, value_date=date(2027, 2, 28), amount_agorot=9_900,
                              description="הפקדה לא מזוהה", match_status="unmatched")
    db.add_all(lines + [stray])
    db.commit()
    return {"building": building, "stray": stray, "expense": expense, "chair_person_id": chair.person_id}


def test_criterion_5_month_close_is_blocked_with_a_gap_list_while_a_bank_line_is_unmatched(db, february):
    building, stray = february["building"], february["stray"]
    report = reports.close_month(db, building.id, "2027-02")
    db.commit()
    assert report.status == m.ReportStatus.BLOCKED
    assert report.committee_pdf_path is None and report.residents_pdf_path is None
    gaps = report.totals_json["gaps"]
    assert [g["kind"] for g in gaps] == ["unmatched_transaction"]
    assert gaps[0]["transaction_id"] == stray.id and gaps[0]["amount_agorot"] == 9_900 and "הפקדה לא מזוהה" in gaps[0]["text"]
    # the committee and the owner are told, with the list (plan 4.7 step 1), once
    told = [t for t in outbox_texts(db) if "אי אפשר עדיין לסגור את חודש פברואר 2027" in t]
    assert len(told) == 2 and all("הפקדה לא מזוהה" in t and "99.00" in t for t in told)
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "month_close_blocked")) is not None
    reports.close_month(db, building.id, "2027-02")
    db.commit()
    assert len([t for t in outbox_texts(db) if "אי אפשר עדיין לסגור" in t]) == 2, "no second round of messages"

    # the line is identified -> the same month closes and both versions exist
    bank_import.match_to_unit(db, building.id, stray.id, unit_by_number(db, building, 6).id)
    closed = reports.retry_blocked(db, building.id)
    db.commit()
    assert [r.period for r in closed] == ["2027-02"] and report.status == m.ReportStatus.SENT
    storage = files.get_storage()
    assert storage.read(report.committee_pdf_path)[:5] == b"%PDF-" and storage.read(report.residents_pdf_path)[:5] == b"%PDF-"


def test_statement_that_does_not_reach_the_end_of_the_month_also_blocks(db, february):
    building, stray = february["building"], february["stray"]
    db.delete(stray)                                        # now the last bank line is of 15 February
    db.commit()
    report = reports.close_month(db, building.id, "2027-02")
    assert report.status == m.ReportStatus.BLOCKED
    assert [g["kind"] for g in report.totals_json["gaps"]] == ["statement_incomplete"]
    assert "28.2.2027" in report.totals_json["gaps"][0]["text"]


def test_report_totals_equal_the_ledger_to_the_agora_and_expenses_link_to_the_invoice(client, db, february):
    building, expense = february["building"], february["expense"]
    bank_import.ignore_transaction(db, building.id, february["stray"].id, "העברה בין חשבונות")
    report = reports.close_month(db, building.id, "2027-02")
    db.commit()
    assert report.status == m.ReportStatus.SENT
    totals = ledger.ledger_totals(db, building.id, date(2027, 2, 1), date(2027, 2, 28))
    assert (totals.income_agorot, totals.expenses_agorot) == (175_000, 120_000)
    stored = report.totals_json
    assert stored["income_agorot"] == 175_000 and stored["expenses_agorot"] == 120_000 and stored["net_agorot"] == 55_000
    assert stored["bank_opening_agorot"] == 500_000 and stored["bank_closing_agorot"] == 500_000 + 175_000 - 120_000 + 9_900
    assert stored["collection_rate_bp"] == 8_333 and stored["total_debt_agorot"] == 35_000 and stored["units_in_debt"] == 1
    pdf = files.get_storage().read(report.committee_pdf_path)
    text = pdf_text(pdf)
    for printed in ("1,750.00", "1,200.00", "550.00", "5,000.00", "5,649.00", "83.33%", "350.00"):
        assert printed in text, printed
    assert has_text("מבריק שירותי ניקיון", text) and "INV-77" in text and has_text("פברואר 2027", text)
    # criterion 7: the link of the expense downloads the invoice file itself
    link = f"http://testserver/dashboard/{building.id}/expenses/{expense.id}/invoice"
    assert pdf_links(pdf) == [link]
    committee_user = make_user(db, "admin", None, "מנהל")
    db.commit()
    response = client.get(link, headers=auth_headers(committee_user))
    assert response.status_code == 200 and response.content == b"%PDF-1.4 cleaning invoice"
    # the committee version lists the debtor's unit; the residents' version does not
    residents = pdf_text(files.get_storage().read(report.residents_pdf_path))
    assert has_text("חוב בפיגור", text) and not has_text("שלב הטיפול", residents)


def test_report_goes_to_committee_and_owners_but_never_to_tenants_and_respects_remove(db, february):
    building = february["building"]
    bank_import.ignore_transaction(db, building.id, february["stray"].id, "לא שייך")
    tenant = db.scalar(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                       .where(m.UnitPerson.role == m.UnitRole.TENANT))
    quiet_owner = unit_by_number(db, building, 3).unit_persons[0].person
    quiet_owner.comms_level = m.CommsLevel.ESSENTIAL_ONLY          # wrote "הסר"
    db.commit()
    report = reports.close_month(db, building.id, "2027-02")
    db.commit()
    assert report.status == m.ReportStatus.SENT and report.sent_at is not None
    rows = list(db.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT)))
    by_file = {}
    for row in rows:
        by_file.setdefault(row.payload_json["file_path"], set()).add(row.to_phone)
    committee_phones = {p.phone_e164 for p in common.committee_people(db, building.id)}
    assert by_file[report.committee_pdf_path] == committee_phones, "the confidential version goes to the committee only"
    residents_phones = by_file[report.residents_pdf_path]
    assert tenant is not None and tenant.phone_e164 not in residents_phones | committee_phones, "a tenant gets no report"
    assert quiet_owner.phone_e164 not in residents_phones, "an owner who wrote 'remove' is not sent the report"
    assert len(residents_phones) == 6 - 2 - 1                      # six owners, two on the committee, one wrote 'remove'
    assert not residents_phones & committee_phones


def test_owner_reviews_the_report_in_the_first_three_months_of_a_building(client, db, february):
    building = february["building"]
    building.start_date = date(2026, 12, 1)                        # February is the third month
    bank_import.ignore_transaction(db, building.id, february["stray"].id, "לא שייך")
    admin = make_user(db, "admin", None, "מנהל")
    db.commit()
    report = reports.close_month(db, building.id, "2027-02")
    db.commit()
    assert report.status == m.ReportStatus.DRAFT and report.sent_at is None
    assert not list(db.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT))), "nothing is sent before the review"
    assert any("ממתין לבדיקה לפני שליחה" in t for t in outbox_texts(db))
    headers = {**auth_headers(admin), "Accept": "text/html"}
    assert "ממתינים לבדיקה" in client.get("/admin/reports", headers=headers).text
    sent = client.post(f"/admin/reports/{report.id}/send", headers=headers, follow_redirects=False)
    assert sent.status_code == 303
    fresh(db)
    report = db.get(m.MonthlyReport, report.id)
    assert report.status == m.ReportStatus.SENT
    actions = set(db.scalars(select(m.AuditLog.action).where(m.AuditLog.entity == "monthly_reports")))
    assert {"month_closed", "monthly_report_reviewed", "monthly_report_sent"} <= actions
    assert reports.needs_owner_review(building, "2027-03") is False


def test_the_scheduled_job_of_the_3rd_closes_the_previous_month(db, february):
    building = february["building"]
    bank_import.ignore_transaction(db, building.id, february["stray"].id, "לא שייך")
    db.commit()
    assert "monthly_close_and_report" in scheduler.registered_jobs()
    assert scheduler.run_scheduled("monthly_close_and_report", NOW) is True
    assert scheduler.run_scheduled("monthly_close_and_report", NOW) is False, "the same month is not closed twice"
    fresh(db)
    report = reports.get_report(db, building.id, "2027-02")
    assert report is not None and report.status == m.ReportStatus.SENT
    # January and July: the six-monthly statement; January: the annual pack as well
    january = datetime(2028, 1, 3, 7, 0, tzinfo=timeutil.local_tz())
    timeutil.set_clock(lambda: january)
    scheduler.run_scheduled("monthly_close_and_report", january)
    fresh(db)
    titles = set(db.scalars(select(m.Document.title).where(m.Document.building_id == building.id)))
    assert any("חצי שנתי" in t and "יולי עד דצמבר 2027" in t for t in titles) and "חבילת אסיפה שנתית 2027" in titles


def test_criterion_10_half_year_statement_has_every_part_of_section_16(db, february):
    building = february["building"]
    text = pdf_text(reports.half_year_report_pdf(db, building.id, 2027, 1))
    assert len(reports.SECTION_16_HEADINGS) == 7
    for heading in reports.SECTION_16_HEADINGS:
        assert has_text(heading, text), heading
    for part in ("לתקנון המצוי שבתוספת לחוק המקרקעין", "קבלה ממוספרת", "חשבונית או קבלה על שם הנציגות", "מובא לאישור האסיפה הכללית",
                 "הבנק הבינלאומי", "000123456", "רשאי לעיין", "השנה הקלנדרית", "המספור רציף"):
        assert has_text(part, text), part
    totals = ledger.ledger_totals(db, building.id, date(2027, 1, 1), date(2027, 6, 30))
    assert common.ils(totals.income_agorot) in text and common.ils(totals.expenses_agorot) in text
    import re

    squeezed = re.sub(r"\s+", "", text)
    assert not re.search(r"דירה\d", squeezed) and not re.search(r"\dהריד", squeezed), "the statement goes to all owners: no unit numbers"


def test_annual_pack_has_report_budget_and_invitation(db, february):
    building = february["building"]
    archive = zipfile.ZipFile(io.BytesIO(reports.annual_pack(db, building.id, 2027)))
    assert sorted(archive.namelist()) == ["annual-report-2027.pdf", "assembly-invitation.pdf", "budget-proposal-2028.pdf"]
    assert has_text("דוח כספי שנתי לשנת 2027", pdf_text(archive.read("annual-report-2027.pdf")))
    budget = pdf_text(archive.read("budget-proposal-2028.pdf"))
    assert has_text("הצעת תקציב לשנת 2028", budget) and "14,400.00" in budget      # 1,200 a month over 12 months
    assert "25,200.00" in budget                                                    # 6 units x 350 x 12
    assert has_text("הזמנה לאסיפה כללית שנתית", pdf_text(archive.read("assembly-invitation.pdf")))


def test_criterion_9_full_export_has_every_item_of_plan_4_8_step_4(client, db, february):
    building = february["building"]
    committee = db.scalar(select(m.User).where(m.User.role == "committee"))
    if committee is None:
        committee = m.User(person_id=february["chair_person_id"], role="committee")
        db.add(committee)
    db.add(m.BuildingVendor(building_id=building.id, vendor_id=february["expense"].vendor_id, trade="cleaning",
                            is_default=True, contract_monthly_agorot=120_000))
    db.add(m.Ticket(building_id=building.id, category="plumbing", description="נזילה בלובי", location="לובי", status="new"))
    db.commit()
    response = client.post(f"/dashboard/{building.id}/export", headers=auth_headers(committee))
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = archive.namelist()
    assert archive.testzip() is None
    for number in range(1, 7):                                         # statements of all units
        assert f"01-unit-statements/unit-{number}.pdf" in names and f"01-unit-statements/unit-{number}.csv" in names
    assert {"02-ledger/ledger.csv", "02-ledger/ledger.pdf"} <= set(names)                    # ledger, CSV + PDF
    assert "03-invoices/index.csv" in names and any(n.startswith("03-invoices/invoice-") for n in names)   # invoices
    receipts = [n for n in names if n.startswith("04-receipts/receipt-")]
    assert len(receipts) == 5 and "04-receipts/index.csv" in names                         # every receipt
    assert "נזילה בלובי" in archive.read("05-open-tickets/open-tickets.csv").decode("utf-8-sig")   # open tickets
    vendors_csv = archive.read("06-vendors/vendors.csv").decode("utf-8-sig")                   # vendors and contracts
    assert "מבריק שירותי ניקיון" in vendors_csv and "1,200.00" in vendors_csv
    assert "07-debt-notices/debt-actions.csv" in names                                      # history of debt notices
    assert has_text("דוח סגירה", pdf_text(archive.read("08-closing-report/closing-report.pdf")))   # closing report
    assert "README.txt" in names
    for folder, _title in reports.EXPORT_ITEMS[:8]:
        assert any(n.startswith(folder) for n in names), folder
    assert "תשלום מדירה 1" in archive.read("02-ledger/ledger.csv").decode("utf-8-sig")
    assert archive.read(f"03-invoices/invoice-{february['expense'].id}.pdf") == b"%PDF-1.4 cleaning invoice"
    fresh(db)
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "full_export_built")) is not None


def test_export_does_not_hold_the_write_lock_while_it_builds_and_runs_once_per_building(client, db, february, monkeypatch):
    """The export once held the database write lock for the whole build (minutes on a large
    building): every other write waited and failed. Now the build only reads, and a second
    export of the same building is refused while the first one runs."""
    from sqlalchemy import func

    from app.core.db import new_session
    from app.dashboard import routes_committee

    building = february["building"]
    committee = db.scalar(select(m.User).where(m.User.role == "committee"))
    if committee is None:
        committee = m.User(person_id=february["chair_person_id"], role="committee")
        db.add(committee)
        db.commit()
    headers = auth_headers(committee)
    seen: dict = {}
    real_build = reports.build_export

    def build(session, building_id, **kwargs):
        # while the zip is being built another connection can write at once
        other = new_session()
        try:
            common.write_lock(other)
            other.add(m.AuditLog(action="written_during_export", entity="buildings", entity_id=building_id))
            other.commit()
            seen["wrote"] = True
        finally:
            other.close()
        seen["second"] = client.post(f"/dashboard/{building_id}/export", headers=headers, follow_redirects=False)
        return real_build(session, building_id, **kwargs)

    monkeypatch.setattr(reports, "build_export", build)
    response = client.post(f"/dashboard/{building.id}/export", headers=headers)
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert seen["wrote"] is True
    assert seen["second"].status_code == 303 and seen["second"].headers["location"].endswith("/export")
    assert not routes_committee._exporting, "the building is released when the export ends"
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "full_export_built")) == 1
    assert all(r.file_path for r in db.scalars(select(m.Receipt).where(m.Receipt.building_id == building.id)))
    # and it is released after a failure too
    monkeypatch.setattr(reports, "build_export", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        client.post(f"/dashboard/{building.id}/export", headers=headers)
    except RuntimeError:
        pass
    assert not routes_committee._exporting
