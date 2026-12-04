"""Criterion 9: the claim file (ZIP) holds every item of 01-legal/claim-file-checklist.md."""
from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime, time, timedelta

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from app.billing import charges, claim_file, common, debt, payments
from app.core import documents, files, scheduler, timeutil
from app.core import models as m
from tests.billing.conftest import FEE, make_billing_building, outbox_texts, unit_by_number, units_of
from tests.conftest import REPO, fresh

START = date(2027, 1, 1)
S = m.DebtStage
MINI_PDF = documents.html_to_pdf("<p>scan</p>")


def checklist_filenames() -> dict[int, list[str]]:
    """{item number: [file names]} read from the checklist of package 1 itself."""
    text = (REPO / "01-legal" / "claim-file-checklist.md").read_text(encoding="utf-8")
    out: dict[int, list[str]] = {}
    for line in text.splitlines():
        match = re.match(r"^\|\s*(\d+)\s*\|\s*`([^`]+)`(?:\s*\+\s*`([^`]+)`)?\s*\|", line)
        if match:
            name = match.group(2)
            names = [name]
            if match.group(3):                                  # "`03-unit-ledger.pdf` + `.csv`"
                names.append(name.rsplit(".", 1)[0] + match.group(3))
            out[int(match.group(1))] = names
    return out


def upload(db, building, doc_type, *, unit=None, case=None, data: bytes = MINI_PDF, suffix=".pdf") -> m.Document:
    key = files.get_storage().save(files.building_key(building.id, "documents", f"{doc_type}{suffix}"), data)
    doc = m.Document(building_id=building.id, unit_id=unit.id if unit else None, debt_case_id=case.id if case else None,
                     doc_type=doc_type, file_path=key, original_filename=f"{doc_type}{suffix}", size_bytes=len(data))
    db.add(doc)
    db.flush()
    return doc


def run_to_claim(db, building, unit, chair, *, with_plan: bool) -> m.DebtCase:
    """Drive the real jobs until the claim file is ready. With a plan: approved on day 35,
    broken on day 51, letter prepared on day 66 and approved the same day, file on day 81."""
    last_day = 82 if with_plan else 76
    for day in range(0, last_day):
        today = START + timedelta(days=day)
        with timeutil.frozen_time(datetime.combine(today, time(10, 0))):
            scheduler.run_scheduled("debt_ladder", timeutil.utcnow())
            fresh(db)
            case = db.scalars(select(m.DebtCase).where(m.DebtCase.unit_id == unit.id)).first()
            if with_plan and day == 35:
                debt.create_payment_plan(db, case.id, [{"due_date": "2027-02-20", "amount_agorot": FEE}], chair.id)
            if day == 45:
                debt.record_contact(db, case.id, chair.id, "שוחחתי עם בעל הדירה, הבטיח לשלם עד סוף החודש", "phone")
            letter = debt.last_action(db, case.id, S.WARNING_LETTER) if case else None
            if letter is not None and letter.approved_by_person_id is None:
                debt.approve_warning_letter(db, letter.id, chair.id)
            db.commit()
    return db.scalars(select(m.DebtCase).where(m.DebtCase.unit_id == unit.id)).one()


@pytest.fixture
def debtor(db):
    building = make_billing_building(db, units=3, start=date(2027, 1, 1))
    charges.create_monthly_charges(db, building.id, "2027-01")
    with timeutil.frozen_time(datetime(2027, 1, 3, 12, 0)):
        for unit in units_of(db, building):
            if unit.number != "2":
                payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=FEE,
                                        method="bank_transfer", source="manual", send_receipt=False)
    db.add_all([m.AssemblyResolution(building_id=building.id, held_at=datetime(2026, 12, 1, 18, 0), subject="התקשרות",
                                     share_for_pct=80.0, required_pct=66.67, passed=True)])
    db.flush()
    chair = common.committee_people(db, building.id, approvers=True)[0]
    db.add(m.Agreement(building_id=building.id, type=m.AgreementType.MANAGEMENT, version="1.0",
                       signed_by_person_id=chair.id, signed_at=datetime(2026, 12, 5, 10, 0)))
    db.commit()
    return building, unit_by_number(db, building, 2), chair


def test_claim_file_holds_every_item_of_the_checklist(db, debtor):
    building, unit, chair = debtor
    expected = checklist_filenames()
    assert sorted(expected) == list(range(1, 18))                  # the checklist has 17 items
    case = run_to_claim(db, building, unit, chair, with_plan=True)
    assert case.stage == S.CLAIM_READY
    # the committee uploads its own documents (items 5, 6, 8, 12)
    upload(db, building, "fee_resolution")
    upload(db, building, "committee_appointment")
    upload(db, building, "land_registry_extract", unit=unit)
    upload(db, building, "delivery_proof", case=case)
    upload(db, building, "delivery_proof", case=case, data=_png(), suffix=".png")      # a photo of the postal slip
    db.commit()

    with timeutil.frozen_time(datetime(2027, 3, 24, 9, 0)):
        built = debt.build_claim_file(db, case.id)
        db.commit()
    archive = zipfile.ZipFile(io.BytesIO(built.zip_bytes))
    names = set(archive.namelist())
    wanted = {name for item_names in expected.values() for name in item_names}
    assert names == wanted, (wanted - names, names - wanted)       # all 17 items, named as in the checklist
    assert len(names) == 18                                        # item 3 is a PDF and a CSV
    assert built.complete and built.missing == [] and [i.number for i in built.items] == list(range(1, 18))
    assert all(item.present for item in built.items)
    assert built.checks == {"debt_matches_statement": True, "debt_unpaid": True,
                            "warning_letter_approved_and_sent_to_owner": True,
                            "fourteen_days_since_warning_letter": True, "no_active_payment_plan": True}
    assert built.ready
    assert files.get_storage().read(built.file_path) == built.zip_bytes

    # every PDF opens; the text files say what they should
    for name in names:
        data = archive.read(name)
        assert len(data) > 100, name
        if name.endswith(".pdf"):
            assert data[:5] == b"%PDF-" and len(PdfReader(io.BytesIO(data)).pages) >= 1, name
    ledger_csv = archive.read("03-unit-ledger.csv").decode("utf-8-sig")
    assert ledger_csv.strip().splitlines()[-1].endswith(",350.00")     # the statement balance: January is unpaid
    readme = archive.read("17-readme.txt").decode("utf-8")
    assert "התיק שלם" in readme and "אינה מנסחת את כתב התביעה" in readme and "תשלום האגרה" in readme
    assert "טיוטה לבדיקת עורך דין" in readme
    for number in range(1, 18):
        assert f"{number}. " in readme
    # merged items: the letter itself follows its cover page; both delivery proofs are inside item 12
    assert len(PdfReader(io.BytesIO(archive.read("11-warning-letter.pdf"))).pages) >= 2
    assert len(PdfReader(io.BytesIO(archive.read("10-arrears-notice.pdf"))).pages) >= 2
    assert len(PdfReader(io.BytesIO(archive.read("12-delivery-proof.pdf"))).pages) == 3
    debt_text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(archive.read("04-debt-calculation.pdf"))).pages)
    assert "350.00" in debt_text
    # the day-75 action stored the first version of the file and told the committee what was missing then
    action = debt.last_action(db, case.id, S.CLAIM_READY)
    assert action.document_file_path.endswith(".zip")
    assert any("חסרים המסמכים" in t and "נסח רישום" in t for t in outbox_texts(db, chair.phone_e164))


def _png() -> bytes:
    import base64

    return base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def test_missing_uploads_make_the_file_incomplete_but_it_is_still_built(db, debtor):
    building, unit, chair = debtor
    case = run_to_claim(db, building, unit, chair, with_plan=False)
    assert case.stage == S.CLAIM_READY
    with timeutil.frozen_time(datetime(2027, 3, 18, 9, 0)):
        built = claim_file.build_claim_file(db, case.id, save=False)
    assert not built.complete and not built.ready
    assert built.missing == ["05-fee-resolution.pdf", "06-committee-appointment.pdf", "08-ownership.pdf",
                             "12-delivery-proof.pdf"]
    names = set(zipfile.ZipFile(io.BytesIO(built.zip_bytes)).namelist())
    assert "14-payment-plan.pdf" not in names                     # there was no plan: the item is not required
    plan_item = next(i for i in built.items if i.number == 14)
    assert not plan_item.mandatory and not plan_item.present
    assert {"01-index.pdf", "02-facts-summary.pdf", "03-unit-ledger.pdf", "03-unit-ledger.csv", "04-debt-calculation.pdf",
            "07-bylaws.pdf", "09-reminders.pdf", "10-arrears-notice.pdf", "11-warning-letter.pdf", "13-contact-log.pdf",
            "15-management-agreement.pdf", "16-expenses-summary.pdf", "17-readme.txt"} == names
    readme = zipfile.ZipFile(io.BytesIO(built.zip_bytes)).read("17-readme.txt").decode("utf-8")
    assert "התיק אינו שלם" in readme and "נסח רישום" in readme and "חסר: יש להשלים" in readme
    # an agreed-bylaws building must upload the bylaws; a non-PDF upload is kept in its own format
    building.bylaws_type = m.BylawsType.AGREED
    with timeutil.frozen_time(datetime(2027, 3, 18, 9, 0)):
        assert "07-bylaws.pdf" in claim_file.build_claim_file(db, case.id, save=False).missing
        upload(db, building, "agreed_bylaws", data=b"word document bytes " * 20, suffix=".docx")
        again = claim_file.build_claim_file(db, case.id, save=False)
    assert "07-bylaws.pdf" not in again.missing and "07-bylaws.docx" in again.filenames


def test_documents_of_another_unit_or_building_are_never_included(db, debtor):
    building, unit, chair = debtor
    case = run_to_claim(db, building, unit, chair, with_plan=False)
    other_building = make_billing_building(db, units=2, name="אחר 5")
    other_unit = unit_by_number(db, building, 3)
    upload(db, other_building, "fee_resolution")
    upload(db, building, "land_registry_extract", unit=other_unit)         # the neighbour's extract
    with timeutil.frozen_time(datetime(2027, 3, 18, 9, 0)):
        built = claim_file.build_claim_file(db, case.id, save=False)
    assert "05-fee-resolution.pdf" in built.missing and "08-ownership.pdf" in built.missing


def test_checks_fail_before_the_fourteen_days_passed(db, debtor):
    building, unit, chair = debtor
    for day in range(0, 62):
        with timeutil.frozen_time(datetime.combine(START + timedelta(days=day), time(10, 0))):
            scheduler.run_scheduled("debt_ladder", timeutil.utcnow())
            fresh(db)
            case = db.scalars(select(m.DebtCase).where(m.DebtCase.unit_id == unit.id)).first()
            letter = debt.last_action(db, case.id, S.WARNING_LETTER) if case else None
            if letter is not None and letter.approved_by_person_id is None:
                debt.approve_warning_letter(db, letter.id, chair.id)
            db.commit()
    with timeutil.frozen_time(datetime(2027, 3, 5, 9, 0)):
        built = claim_file.build_claim_file(db, case.id, save=False)
    assert built.checks["warning_letter_approved_and_sent_to_owner"] is True
    assert built.checks["fourteen_days_since_warning_letter"] is False and not built.ready
