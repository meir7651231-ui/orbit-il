"""The apartment owner's view: /owner/...

An owner sees the statement of the unit(s) he or she owns, and the building's reports in
the residents' version (debt as one total, no names, no unit numbers): plan 2.6, and
section 16(c) of the standard bylaws (the right to inspect the accounts). A tenant has no
access here (plan 2.3 finding 23): the pages are limited to units the person OWNS today.

The paths carry no {building_id} on purpose: the isolation test requires that an
owner_viewer is refused on every building route. Everything here is derived from the
logged-in person: user.owned_unit_ids and user.owned_building_ids.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import ledger, payments, receipts
from app.core import audit
from app.core.auth import CurrentUser, get_current_user
from app.core.db import get_db
from app.core.models import Building, Document, Expense, MonthlyReport, Payment, Receipt, ReportStatus, Unit
from app.core.timeutil import local_today
from app.dashboard import reports, web
from app.dashboard.web import render

NO_UNIT = "הדף הזה מיועד לבעלי דירות. לא רשומה דירה בבעלותך."


def require_owner(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if not user.owned_unit_ids:
        raise HTTPException(status_code=403, detail=NO_UNIT)
    return user


router = APIRouter(prefix="/owner", tags=["owner"], dependencies=[Depends(require_owner)])


def own_unit(db: Session, user: CurrentUser, unit_id: int) -> Unit:
    """404 for every unit the person does not own (also when it exists: nothing leaks)."""
    if unit_id not in user.owned_unit_ids:
        raise HTTPException(status_code=404, detail="הדירה לא נמצאה")
    return db.get(Unit, unit_id)


def sent_reports(db: Session, building_ids: set[int]) -> list[MonthlyReport]:
    if not building_ids:
        return []
    return list(db.scalars(select(MonthlyReport).where(
        MonthlyReport.building_id.in_(building_ids), MonthlyReport.status == ReportStatus.SENT,
        MonthlyReport.residents_pdf_path.is_not(None)).order_by(MonthlyReport.period.desc())))


@router.get("", response_class=HTMLResponse)
def home(request: Request, user: CurrentUser = Depends(require_owner), db: Session = Depends(get_db)) -> HTMLResponse:
    units = []
    for unit in db.scalars(select(Unit).where(Unit.id.in_(user.owned_unit_ids)).order_by(Unit.building_id, Unit.id)):
        units.append({"unit": unit, "building": db.get(Building, unit.building_id), "balance": payments.unit_balance(db, unit.id)})
    today = local_today()
    return render(request, "owner/home.html", user=user, section="owner", title="הדירה שלי", units=units,
                  reports=sent_reports(db, user.owned_building_ids),
                  buildings={b.id: b for b in db.scalars(select(Building).where(Building.id.in_(user.owned_building_ids)))},
                  half_year=today.year if today.month > 6 else today.year - 1, half=1 if today.month > 6 else 2)


@router.get("/units/{unit_id}", response_class=HTMLResponse)
def unit_statement(request: Request, unit_id: int, user: CurrentUser = Depends(require_owner),
                   db: Session = Depends(get_db)) -> HTMLResponse:
    unit = own_unit(db, user, unit_id)
    return render(request, "owner/unit.html", user=user, section="owner", title=f"כרטסת דירה {unit.number}", unit=unit,
                  building=db.get(Building, unit.building_id), unit_statement=ledger.unit_statement(db, unit.id),
                  receipts=receipts.list_receipts(db, unit.id, limit=24))


@router.get("/units/{unit_id}/statement.{fmt}")
def unit_statement_file(unit_id: int, fmt: str, user: CurrentUser = Depends(require_owner),
                        db: Session = Depends(get_db)) -> Response:
    unit = own_unit(db, user, unit_id)
    if fmt == "csv":
        data = ledger.unit_statement_csv(db, unit.id)
    elif fmt == "pdf":
        data = ledger.unit_statement_pdf(db, unit.id)
    else:
        raise HTTPException(status_code=404, detail="הקובץ לא נמצא")
    return web.bytes_response(data, f"karteset-dira-{unit.number}.{fmt}")


@router.get("/units/{unit_id}/half-year.pdf")
def half_year(unit_id: int, year: int, half: int, user: CurrentUser = Depends(require_owner),
              db: Session = Depends(get_db)) -> Response:
    """The six-monthly statement of the unit's building (it names no unit and no person)."""
    unit = own_unit(db, user, unit_id)
    if half not in (1, 2) or not 2000 <= year <= 2100:
        raise HTTPException(status_code=422, detail="התקופה אינה תקינה")
    return web.bytes_response(reports.half_year_report_pdf(db, unit.building_id, year, half),
                              f"doch-chatzi-shnati-{year}-{half}.pdf", inline=True)


@router.get("/receipts/{receipt_id}.pdf")
def receipt_file(receipt_id: int, user: CurrentUser = Depends(require_owner), db: Session = Depends(get_db)) -> Response:
    receipt = db.get(Receipt, receipt_id)
    payment = db.get(Payment, receipt.payment_id) if receipt is not None else None
    if payment is None or payment.unit_id not in user.owned_unit_ids:
        raise HTTPException(status_code=404, detail="הקבלה לא נמצאה")
    key = receipts.ensure_pdf(db, receipt)
    db.commit()
    return web.file_response(key, filename=f"kabala-{receipt.number:06d}.pdf", inline=True)


@router.get("/reports/{report_id}.pdf")
def report_file(report_id: int, user: CurrentUser = Depends(require_owner), db: Session = Depends(get_db)) -> Response:
    """Always the residents' version, and only once the report was sent."""
    report = db.get(MonthlyReport, report_id)
    if (report is None or report.building_id not in user.owned_building_ids or report.status != ReportStatus.SENT
            or not report.residents_pdf_path):
        raise HTTPException(status_code=404, detail="הדוח לא נמצא")
    audit.record(db, action="report_downloaded", entity="monthly_reports", entity_id=report.id,
                 building_id=report.building_id, after={"version": "residents"})
    db.commit()
    return web.file_response(report.residents_pdf_path, filename=f"doch-chodshi-{report.period}.pdf", inline=True)


@router.get("/documents/{document_id}/file")
def generated_document(document_id: int, user: CurrentUser = Depends(require_owner), db: Session = Depends(get_db)) -> Response:
    """Six-monthly statements and annual packs the system produced (never committee uploads)."""
    doc = db.get(Document, document_id)
    if doc is None or doc.building_id not in user.owned_building_ids or doc.notes != "generated":
        raise HTTPException(status_code=404, detail="המסמך לא נמצא")
    return web.file_response(doc.file_path, filename=doc.original_filename or f"document-{doc.id}")


@router.get("/expenses/{expense_id}/invoice")
def expense_invoice(expense_id: int, user: CurrentUser = Depends(require_owner), db: Session = Depends(get_db)) -> Response:
    """The invoice links of the residents' report (bylaws 16(c): an owner may inspect the vouchers)."""
    expense = db.get(Expense, expense_id)
    if expense is None or expense.building_id not in user.owned_building_ids:
        raise HTTPException(status_code=404, detail="החשבונית לא נמצאה")
    data, filename = reports.expense_voucher(db, expense)
    return web.bytes_response(data, filename, inline=True)
