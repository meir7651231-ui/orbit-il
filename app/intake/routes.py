"""Committee screens of the e-mail intake (package 10): /dashboard/{building_id}/mail and
/dashboard/{building_id}/utilities. Created with auth.building_router(), like every committee
screen: the committee of the building and the company owner get in; a committee member of
another building, an apartment owner and an anonymous caller do not (tests/core/test_isolation.py).

Who may do what: every action here is open to a committee member of the building and to the
owner, except replacing the building's address (owner only). Confirming a bill only RECORDS
the expense; approving it stays with a committee member who may approve, on the expenses screen.
"""
from __future__ import annotations

from datetime import date

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing.common import BillingError, to_agorot
from app.core import audit
from app.core.auth import CurrentUser, building_router, get_current_user
from app.core.db import get_db
from app.core.models import (
    Building,
    BuildingVendor,
    MailAttachment,
    MailMessage,
    MailSender,
    UtilityBill,
    UtilityNotice,
    Vendor,
)
from app.dashboard import web
from app.dashboard.routes_committee import building_of, own, page, url
from app.dashboard.web import redirect
from app.intake import (
    BILL_STATUS_HE,
    KIND_HE,
    MESSAGE_STATUS_HE,
    NOTICE_TYPE_HE,
    UNIT_HE,
    UTILITIES,
    UTILITY_HE,
    bills,
    pipeline,
    service,
    trust,
)

router = building_router("/dashboard", tags=["intake"])


def _labels() -> dict:
    return {"utilities": UTILITIES, "utility_he": UTILITY_HE, "unit_he": UNIT_HE, "message_status_he": MESSAGE_STATUS_HE,
            "bill_status_he": BILL_STATUS_HE, "kind_he": KIND_HE, "notice_type_he": NOTICE_TYPE_HE}


def _vendors(db: Session, building_id: int) -> list[Vendor]:
    return list(db.scalars(select(Vendor).join(BuildingVendor, BuildingVendor.vendor_id == Vendor.id)
                           .where(BuildingVendor.building_id == building_id).order_by(Vendor.name)).unique())


def _done(db: Session, target: str, action, ok: str) -> Response:
    try:
        action()
    except (bills.BillError, trust.TrustError) as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    db.commit()
    return redirect(target, ok=ok)


# ---- the mail queue --------------------------------------------------------------------------
@router.get("/mail", response_class=HTMLResponse)
def mail_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
              db: Session = Depends(get_db)) -> HTMLResponse:
    address = trust.address_of(db, building.id)
    queue = service.mail_queue(db, building.id)
    return page(request, "intake/mail.html", user, building, db, title="דואר נכנס", address=trust.full_address(address),
                has_address=address is not None, senders=trust.senders(db, building.id), waiting=queue["waiting"],
                recent=queue["recent"][:30], vendors=_vendors(db, building.id), is_admin=user.is_admin, **_labels())


@router.post("/mail/address")
def create_address(building_id: int, replace: str = "", user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    target = url(building_id, "/mail")
    if trust.address_of(db, building_id) is not None:
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="החלפת כתובת הדואר של הבניין שמורה למנהל החברה.")
        with audit.actor(user.actor):
            trust.rotate_address(db, building_id)
        db.commit()
        return redirect(target, ok="הכתובת הוחלפה. הכתובת הקודמת אינה פעילה עוד; יש לעדכן את הספקים.")
    with audit.actor(user.actor):
        trust.address_of(db, building_id, create=True)
    db.commit()
    return redirect(target, ok="נוצרה כתובת דואר לבניין.")


@router.post("/mail/senders")
async def approve_sender(building_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                         db: Session = Depends(get_db)) -> Response:
    form = await request.form()
    vendor_id = int(form["vendor_id"]) if str(form.get("vendor_id") or "").isdigit() else None
    if vendor_id is not None and vendor_id not in {v.id for v in _vendors(db, building_id)}:
        raise HTTPException(status_code=404, detail="הספק לא נמצא בבניין הזה")
    with audit.actor(user.actor):
        return _done(db, url(building_id, "/mail"), lambda: trust.approve_sender(
            db, building_id, str(form.get("pattern") or ""), by_person_id=user.person_id, label=str(form.get("label") or ""),
            utility=str(form.get("utility") or "") or None, vendor_id=vendor_id), "השולח אושר לבניין.")


@router.post("/mail/senders/{sender_id}/remove")
def remove_sender(building_id: int, sender_id: int, user: CurrentUser = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> Response:
    sender = own(db, MailSender, sender_id, building_id, "השולח")
    with audit.actor(user.actor):
        trust.remove_sender(db, sender)
    db.commit()
    return redirect(url(building_id, "/mail"), ok="השולח הוסר. הודעות ממנו ייכנסו מעכשיו להסגר.")


@router.post("/mail/messages/{message_id}/release")
def release_message(building_id: int, message_id: int, user: CurrentUser = Depends(get_current_user),
                    db: Session = Depends(get_db)) -> Response:
    message = own(db, MailMessage, message_id, building_id, "ההודעה")
    with audit.actor(user.actor):
        return _done(db, url(building_id, "/mail"), lambda: pipeline.release(db, message, person_id=user.person_id),
                     "ההודעה נקראה. חשבון שנמצא בה ממתין לאישור; השולח לא אושר.")


@router.post("/mail/messages/{message_id}/reject")
def reject_message(building_id: int, message_id: int, user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    message = own(db, MailMessage, message_id, building_id, "ההודעה")
    with audit.actor(user.actor):
        return _done(db, url(building_id, "/mail"), lambda: pipeline.reject_message(db, message, person_id=user.person_id),
                     "ההודעה נדחתה. דבר לא נרשם ממנה.")


@router.get("/mail/attachments/{attachment_id}")
def attachment_file(building_id: int, attachment_id: int, db: Session = Depends(get_db)) -> Response:
    attachment = own(db, MailAttachment, attachment_id, building_id, "הקובץ")
    if attachment.file_path is None:
        raise HTTPException(status_code=404, detail="הקובץ לא נשמר")
    audit.record(db, action="mail_attachment_downloaded", entity="mail_attachments", entity_id=attachment.id, building_id=building_id)
    db.commit()
    return web.file_response(attachment.file_path, filename=attachment.filename)       # always a download, nosniff


def _date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise bills.BillError("אחד התאריכים אינו תקין.") from exc


def _money(value: object) -> int | None:
    text = str(value or "").replace(",", "").replace("₪", "").strip()
    if not text:
        return None
    try:
        amount = to_agorot(text)
    except (BillingError, ValueError, ArithmeticError) as exc:
        raise bills.BillError("אחד הסכומים אינו תקין. יש להקליד מספר, למשל 1180 או 1180.50.") from exc
    if amount <= 0:
        raise bills.BillError("סכום חייב להיות גדול מאפס.")
    return amount


def _quantity(value: object) -> int | None:
    text = str(value or "").replace(",", "").strip()
    if not text:
        return None
    whole, _, frac = text.partition(".")
    if not whole.isdigit() or (frac and not frac.isdigit()):
        raise bills.BillError("הצריכה אינה מספר תקין.")
    return int(whole) * 1000 + int((frac + "000")[:3])


def _corrections(form) -> dict:
    unit = str(form.get("consumption_unit") or "")
    return {"utility": str(form.get("utility") or "other"), "supplier_name": str(form.get("supplier_name") or "")[:200],
            "document_number": str(form.get("document_number") or "")[:60], "period_start": _date(form.get("period_start")),
            "period_end": _date(form.get("period_end")), "amount_agorot": _money(form.get("amount")),
            "amount_net_agorot": _money(form.get("amount_net")), "vat_agorot": _money(form.get("vat")),
            "due_date": _date(form.get("due_date")), "issue_date": _date(form.get("issue_date")),
            "consumption_milli": _quantity(form.get("consumption")), "consumption_unit": unit if unit in UNIT_HE else None,
            "meter_number": str(form.get("meter_number") or "")[:60]}


@router.post("/mail/bills/{bill_id}")
async def decide_bill(building_id: int, bill_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                      db: Session = Depends(get_db)) -> Response:
    """One form, three buttons: save the corrections, confirm (records the expense), reject."""
    bill = own(db, UtilityBill, bill_id, building_id, "החשבון")
    form = await request.form()
    action = str(form.get("action") or "save")
    target = url(building_id, "/mail")

    def run() -> None:
        if action == "reject":
            bills.reject(db, bill, person_id=user.person_id)
        else:
            bills.correct(db, bill, _corrections(form), person_id=user.person_id)
            if action == "confirm":
                bills.confirm(db, bill, person_id=user.person_id)
        pipeline.settle(db, bill.message_id)

    ok = {"reject": "החשבון נדחה. לא נרשמה הוצאה.", "confirm": "החשבון נרשם כהוצאה וממתין לאישור הנציגות במסך ההוצאות.",
          "save": "התיקונים נשמרו. החשבון עדיין ממתין לאישור."}.get(action, "נשמר.")
    with audit.actor(user.actor):
        return _done(db, target, run, ok)


# ---- utilities history -------------------------------------------------------------------------
@router.get("/utilities", response_class=HTMLResponse)
def utilities_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> HTMLResponse:
    return page(request, "intake/utilities.html", user, building, db, title="צריכה וחשבונות",
                summary=service.utility_summary(db, building.id), history=list(reversed(service.utility_history(db, building.id))),
                notices=service.open_notices(db, building.id), **_labels())


@router.post("/utilities/leak-check")
async def leak_check(building_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                     db: Session = Depends(get_db)) -> Response:
    form = await request.form()
    bill_id = int(form["bill_id"]) if str(form.get("bill_id") or "").isdigit() else None
    notice_id = int(form["notice_id"]) if str(form.get("notice_id") or "").isdigit() else None
    if bill_id is not None:
        own(db, UtilityBill, bill_id, building_id, "החשבון")
    if notice_id is not None:
        own(db, UtilityNotice, notice_id, building_id, "ההודעה")
    if bill_id is None and notice_id is None:
        raise HTTPException(status_code=422, detail="לא נבחר חשבון או הודעה.")
    with audit.actor(user.actor):
        ticket = service.open_leak_check(db, building_id, person_id=user.person_id, bill_id=bill_id, notice_id=notice_id)
    db.commit()
    return redirect(url(building_id, f"/tickets/{ticket.id}"),
                    ok="נפתחה קריאה לבדיקת נזילה. היא מטופלת במסלול הרגיל של תקרות ואישורים.")
