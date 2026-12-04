"""Committee screens of feature 2 (package 10): /dashboard/{building_id}/inspections and
/dashboard/{building_id}/weather. Created with auth.building_router(): the committee of the
building and the company owner; nobody else (tests/core/test_isolation.py).

Who may do what: a committee member of the building and the owner may enter an inspection
date with its certificate, set an inspection's tradesperson and interval, and choose the
weather-preparation tasks. Correcting the building's WARNING AREA is the owner's.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.core import audit, files
from app.core.auth import CurrentUser, building_router, get_current_user
from app.core.db import get_db
from app.core.models import Building, BuildingInspection, BuildingVendor, InspectionRecord, Vendor
from app.core.timeutil import local_today
from app.dashboard import web
from app.dashboard.routes_committee import building_of, own, page, url
from app.dashboard.web import redirect
from app.foresight import HAZARD_HE, INSPECTION_STATUS_HE, LEVEL_HE, areas, inspections, weather
from app.intake import files_check

router = building_router("/dashboard", tags=["foresight"])
CERTIFICATE_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic"}
TRADE_HE = {"plumbing": "אינסטלציה", "electric": "חשמל", "cleaning": "ניקיון", "gardening": "גינון", "other": "אחר (מנהל החברה משבץ)"}


def _vendors(db: Session, building_id: int) -> list[Vendor]:
    return list(db.scalars(select(Vendor).join(BuildingVendor, BuildingVendor.vendor_id == Vendor.id)
                           .where(BuildingVendor.building_id == building_id).order_by(Vendor.name)).unique())


def _int(value: object) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


# ---- inspections -----------------------------------------------------------------------------
@router.get("/inspections", response_class=HTMLResponse)
def inspections_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                     db: Session = Depends(get_db)) -> HTMLResponse:
    rows = inspections.calendar_of(db, building)
    db.commit()                                                   # the first visit creates the building's (empty) rows
    records = {r["inspection_id"]: inspections.history(db, r["inspection_id"])[:5] for r in rows}
    return page(request, "foresight/inspections.html", user, building, db, title="לוח בדיקות", rows=rows, records=records,
                vendors=_vendors(db, building.id), status_he=INSPECTION_STATUS_HE, today=local_today())


@router.post("/inspections/{inspection_id}/record")
async def record_inspection(building_id: int, inspection_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                            db: Session = Depends(get_db)) -> Response:
    row = own(db, BuildingInspection, inspection_id, building_id, "הבדיקה")
    target = url(building_id, "/inspections")
    form = await request.form()
    try:
        done_on = date.fromisoformat(str(form.get("done_on") or "").strip())
    except ValueError:
        return redirect(target, err="יש להזין את תאריך הבדיקה.")
    upload = form.get("certificate")
    key = None
    if isinstance(upload, UploadFile) and upload.filename:
        data = await upload.read(files.MAX_UPLOAD_BYTES + 1)
        if Path(upload.filename).suffix.lower() not in CERTIFICATE_SUFFIXES:
            return redirect(target, err="האישור צריך להיות קובץ PDF או תמונה.")
        reason = files_check.refusal(upload.filename, data)
        if reason is not None:
            return redirect(target, err=f"האישור לא נשמר: {reason}")
        key = files.get_storage().save(files.building_key(building_id, "inspections", upload.filename), data)
    try:
        with audit.actor(user.actor):
            inspections.record_done(db, row, done_on=done_on, certificate_file_path=key, person_id=user.person_id,
                                    notes=str(form.get("notes") or ""))
    except inspections.InspectionError as exc:
        db.rollback()
        if key:
            files.get_storage().delete(key)
        return redirect(target, err=str(exc))
    db.commit()
    return redirect(target, ok="תאריך הבדיקה נרשם." + ("" if key else " לא צורף אישור; אפשר להעלות אותו ברישום נוסף של אותו תאריך."))


@router.post("/inspections/{inspection_id}/configure")
async def configure_inspection(building_id: int, inspection_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                               db: Session = Depends(get_db)) -> Response:
    row = own(db, BuildingInspection, inspection_id, building_id, "הבדיקה")
    form = await request.form()
    vendor_id = _int(form.get("vendor_id"))
    if vendor_id is not None and vendor_id not in {v.id for v in _vendors(db, building_id)}:
        raise HTTPException(status_code=404, detail="הספק לא נמצא בבניין הזה")
    try:
        with audit.actor(user.actor):
            inspections.configure(db, row, applicable=form.get("applicable") == "1", interval_months=_int(form.get("interval_months")),
                                  vendor_id=vendor_id, notes=str(form.get("notes") or ""), person_id=user.person_id)
    except inspections.InspectionError as exc:
        db.rollback()
        return redirect(url(building_id, "/inspections"), err=str(exc))
    db.commit()
    return redirect(url(building_id, "/inspections"), ok="ההגדרות נשמרו.")


@router.get("/inspections/records/{record_id}/certificate")
def certificate_file(building_id: int, record_id: int, db: Session = Depends(get_db)) -> Response:
    record = own(db, InspectionRecord, record_id, building_id, "הרישום")
    if not record.certificate_file_path:
        raise HTTPException(status_code=404, detail="לא צורף אישור לרישום הזה")
    audit.record(db, action="inspection_certificate_downloaded", entity="inspection_records", entity_id=record.id, building_id=building_id)
    db.commit()
    return web.file_response(record.certificate_file_path)


# ---- weather preparation -----------------------------------------------------------------------
@router.get("/weather", response_class=HTMLResponse)
def weather_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                 db: Session = Depends(get_db)) -> HTMLResponse:
    return page(request, "foresight/weather.html", user, building, db, title="הכנה למזג אוויר", config=weather.view(db, building),
                runs=weather.recent(db, building.id), all_areas=[(key, value[0]) for key, value in areas.AREAS.items()],
                level_he=LEVEL_HE, hazard_he=HAZARD_HE, trade_he=TRADE_HE, trades=weather.TRADES, is_admin=user.is_admin)


@router.post("/weather")
async def save_weather(building_id: int, request: Request, user: CurrentUser = Depends(get_current_user),
                       db: Session = Depends(get_db)) -> Response:
    form = await request.form()
    choices = {key: {"enabled": form.get(f"task_{key}") == "1", "trade": str(form.get(f"trade_{key}") or "")} for key in weather.TASKS}
    area_keys = None
    if form.get("set_areas") == "1":
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="תיקון אזור האזהרות של הבניין שמור למנהל החברה.")
        area_keys = [str(value) for value in form.getlist("areas")]
    with audit.actor(user.actor):
        weather.save(db, building_id, enabled=form.get("enabled") == "1", min_level=str(form.get("min_level") or ""),
                     notify_residents=form.get("notify_residents") == "1", task_choices=choices, area_keys=area_keys,
                     person_id=user.person_id)
    db.commit()
    return redirect(url(building_id, "/weather"), ok="ההגדרות נשמרו.")
