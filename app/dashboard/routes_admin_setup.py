"""The company owner's master-data screens (package 9).

    /admin/buildings/new                          create a building by hand (the Excel import also creates one)
    /admin/buildings/{building_id}                building details, bank account, fee settings, approval limits
    /admin/buildings/{building_id}/import-file    load the Excel template into a building that has no units yet
    /admin/buildings/{building_id}/committee      committee members, roles, approval and signature rights
    /admin/buildings/{building_id}/vendors        the building's vendors, default vendor and on-call order per trade
    /admin/buildings/{building_id}/activate       going live (app.dashboard.lifecycle.activate_building)
    /admin/buildings/{building_id}/offboarding    ending the engagement (lifecycle.give_notice / close_building)
    /admin/vendors/new, /admin/vendors/{id}       the vendor's own record: trade, licence, insurance, Shabbat, active

Every route requires the admin role (the router's dependency), so a committee member gets 403
on all of them, also for the own building. Why admin only: the committee is elected by the
assembly and its approval rights decide who may spend the building's money, so a member must
not be able to grant them to himself; a vendor record is shared by every building; going live
and leaving send messages to every resident and start or stop the charges.

Activation and offboarding add no logic of their own: they show what will happen, ask for an
explicit confirmation, and call the functions of app/dashboard/lifecycle.py.
"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.billing import common
from app.billing.common import BillingError
from app.core import api as core_api
from app.core import importer
from app.core.auth import CurrentUser, require_admin
from app.core.config import get_settings
from app.core.db import get_db
from app.core.models import (
    Building,
    BuildingStatus,
    BuildingVendor,
    CommitteeMember,
    MandateStatus,
    RecurringMandate,
    Trade,
    Unit,
    Vendor,
)
from app.core.timeutil import local_today
from app.dashboard import lifecycle, routes_admin, routes_committee
from app.dashboard import masterdata as md
from app.dashboard.masterdata import MasterDataError
from app.dashboard.routes_setup import form_of
from app.dashboard.web import fmt_date, redirect

router = APIRouter(prefix="/admin", tags=["admin-setup"], dependencies=[Depends(require_admin)])


def building_of(building_id: int, db: Session = Depends(get_db)) -> Building:
    building = db.get(Building, building_id)
    if building is None:
        raise HTTPException(status_code=404, detail="הבניין לא נמצא")
    return building


def base(building_id: int, tail: str = "") -> str:
    return f"/admin/buildings/{building_id}{tail}"


def page(request: Request, template: str, user: CurrentUser, building: Building, db: Session, **context) -> HTMLResponse:
    """A building screen of the admin: shown inside the building's own menu."""
    return routes_committee.page(request, template, user, building, db, admin_base=base(building.id),
                                 hide_statement_reminder=True, **context)


def done(db: Session, target: str, action, ok) -> Response:
    try:
        result = action()
    except MasterDataError as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    db.commit()
    return redirect(target, ok=ok(result) if callable(ok) else ok)


# =============================================================================================
# Building: create, details, import
# =============================================================================================
def building_form(request: Request, user: CurrentUser, db: Session, building: Building | None, *, values: dict | None = None,
                  error: str | None = None, status: int = 200) -> HTMLResponse:
    context = {"values": values if values is not None else md.building_form_values(building), "error": error,
               "opening_editable": md.opening_balance_editable(db, building), "status": status}
    if building is None:
        return routes_admin.page(request, "setup/building_form.html", user, db, title="בניין חדש", building=None, **context)
    units = db.scalar(select(func.count()).select_from(Unit).where(Unit.building_id == building.id)) or 0
    return page(request, "setup/building_form.html", user, building, db, title="פרטי הבניין", units_total=units,
                approvers=len(common.committee_people(db, building.id, approvers=True)), **context)


def _typed(form: FormData) -> dict:
    """The submitted values, to show the form again as it was typed when something is refused."""
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    values["has_elevator"] = md.flag(form.get("has_elevator"))
    return values


@router.get("/buildings/new", response_class=HTMLResponse)
def building_new(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    return building_form(request, user, db, None)


@router.post("/buildings/new")
def building_create(request: Request, form: FormData = Depends(form_of), user: CurrentUser = Depends(require_admin),
                    db: Session = Depends(get_db)) -> Response:
    try:
        building = md.save_building(db, None, dict(form))
    except MasterDataError as exc:
        db.rollback()
        return building_form(request, user, db, None, values=_typed(form), error=str(exc), status=422)
    db.commit()
    return redirect(base(building.id), ok="הבניין נוצר במצב \"בקליטה\". השלב הבא: לקלוט את קובץ האקסל של הדירות, "
                                          "או להוסיף דירות ידנית, ולרשום את חברי הנציגות.")


@router.get("/buildings/{building_id}", response_class=HTMLResponse)
def building_details(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                     db: Session = Depends(get_db)) -> HTMLResponse:
    return building_form(request, user, db, building)


@router.post("/buildings/{building_id}/details")
def building_save(request: Request, building: Building = Depends(building_of), form: FormData = Depends(form_of),
                  user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    try:
        md.save_building(db, building, dict(form))
    except MasterDataError as exc:
        db.rollback()
        return building_form(request, user, db, db.get(Building, building.id), values=_typed(form), error=str(exc), status=422)
    db.commit()
    return redirect(base(building.id), ok="פרטי הבניין נשמרו. שינוי בשיטת החיוב, בתקציב או בתקרות חל מעכשיו והלאה; "
                                          "חיובים וקריאות שכבר קיימים אינם משתנים.")


@router.post("/buildings/{building_id}/import-file")
async def building_import(request: Request, building: Building = Depends(building_of), file: UploadFile = File(...),
                          user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    """The Excel template (plan 4.1 step 8) into a building that was created by hand and has no
    units yet. With even one error nothing is written (app.core.importer)."""
    try:
        data = await core_api._read_upload(file, {".xlsx"})
    except HTTPException as exc:
        return redirect(base(building.id), err=f"{exc.detail}. יש להעלות את תבנית האקסל (קובץ xlsx).")
    result = importer.import_building(db, data, building_id=building.id)
    if result.ok:
        db.commit()
        return redirect(f"/dashboard/{building.id}/setup/units",
                        ok=f"הקובץ נקלט: {result.units_created} דירות, {result.persons_created} אנשים.")
    db.rollback()
    return routes_admin.page(request, "admin/import_errors.html", user, db, title="שגיאות בקובץ הבניין", status=422,
                             errors=[str(e) for e in result.errors], warnings=[str(w) for w in result.warnings])


# =============================================================================================
# Going live
# =============================================================================================
def _start_date(raw: object):
    today = local_today()
    start = md.day(raw, "יום תחילת השירות") or today
    if not today - timedelta(days=31) <= start <= today + timedelta(days=92):
        raise MasterDataError("יום תחילת השירות צריך להיות בטווח של חודש אחורה עד שלושה חודשים קדימה. נא לבדוק את התאריך.")
    return start


@router.get("/buildings/{building_id}/activate", response_class=HTMLResponse)
def activate_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                  db: Session = Depends(get_db)) -> HTMLResponse:
    checks = md.activation_checks(db, building)
    recipients = len(lifecycle.building_people(db, building.id))
    return page(request, "setup/activate.html", user, building, db, title="הפעלת הבניין", checks=checks,
                blocked=any(c["blocking"] and not c["ok"] for c in checks), recipients=recipients, today=local_today(),
                can_activate=building.status in (BuildingStatus.ONBOARDING, BuildingStatus.LEAD))


@router.post("/buildings/{building_id}/activate")
def activate(building: Building = Depends(building_of), form: FormData = Depends(form_of),
             user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    target = base(building.id, "/activate")
    if not md.flag(form.get("confirm")):
        return redirect(target, err="כדי להפעיל את הבניין יש לסמן את תיבת האישור.")
    if building.status not in (BuildingStatus.ONBOARDING, BuildingStatus.LEAD):
        return redirect(target, err="רק בניין במצב \"בקליטה\" אפשר להפעיל.")
    try:
        start = _start_date(form.get("start_date"))
        if any(c["blocking"] and not c["ok"] for c in md.activation_checks(db, building)):
            raise MasterDataError("אי אפשר להפעיל את הבניין: יש תנאי חובה שלא מולא (מסומן ברשימה).")
        lifecycle.activate_building(db, building.id, start_date=start, by_person_id=user.person_id)
    except (MasterDataError, lifecycle.LifecycleError, BillingError) as exc:
        db.rollback()
        return redirect(target, err=routes_committee.explain(exc) if not isinstance(exc, MasterDataError) else str(exc))
    db.commit()
    return redirect(f"/dashboard/{building.id}",
                    ok=f"הבניין פעיל החל מ-{fmt_date(start)}. החודש הראשון בלי דמי ניהול (עד {fmt_date(building.free_until)}). "
                       "החיובים נוצרו, והודעת הפתיחה נשלחת לדיירים (בשעות השליחה המותרות).")


# =============================================================================================
# Ending the engagement (plan 4.8)
# =============================================================================================
def _offboarding_facts(db: Session, building: Building) -> dict:
    settings = get_settings()
    today = local_today()
    mandates = db.scalar(select(func.count()).select_from(RecurringMandate).join(Unit, Unit.id == RecurringMandate.unit_id)
                         .where(Unit.building_id == building.id, RecurringMandate.status == MandateStatus.ACTIVE)) or 0
    end = building.end_date or today + timedelta(days=settings.OFFBOARDING_NOTICE_DAYS)
    return {"notice_days": settings.OFFBOARDING_NOTICE_DAYS, "anonymize_days": settings.ANONYMIZE_AFTER_DAYS,
            "recipients": len(lifecycle.building_people(db, building.id)), "mandates": mandates, "end_date": end,
            "anonymize_date": end + timedelta(days=settings.ANONYMIZE_AFTER_DAYS),
            "committee": [p.full_name for p in common.committee_people(db, building.id) if p.phone_e164],
            "instant_limit": building.instant_limit_agorot, "today": today,
            "close_due": building.status == BuildingStatus.OFFBOARDING and building.end_date is not None and building.end_date <= today}


@router.get("/buildings/{building_id}/offboarding", response_class=HTMLResponse)
def offboarding_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                     db: Session = Depends(get_db)) -> HTMLResponse:
    return page(request, "setup/offboarding.html", user, building, db, title="סיום התקשרות", **_offboarding_facts(db, building))


@router.post("/buildings/{building_id}/offboarding/notice")
def offboarding_notice(building: Building = Depends(building_of), form: FormData = Depends(form_of),
                       user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    target = base(building.id, "/offboarding")
    if not md.flag(form.get("confirm")):
        return redirect(target, err="כדי לרשום הודעת סיום יש לסמן את תיבת האישור. דבר לא בוצע.")
    try:
        next_contact = md.text_of(form.get("next_contact"), 120, "למי פונים ומשלמים אחרי הסיום", required=True)
        lifecycle.give_notice(db, building.id, by_person_id=user.person_id, next_contact=next_contact)
    except MasterDataError as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    except lifecycle.LifecycleError:
        db.rollback()
        return redirect(target, err="רק בניין פעיל (או בקליטה) יכול לקבל הודעת סיום. דבר לא בוצע.")
    db.commit()
    return redirect(target, ok=f"הודעת הסיום נרשמה. יום השירות האחרון: {fmt_date(building.end_date)}. "
                               "ההודעה לדיירים ולנציגות נשלחת בשעות השליחה המותרות.")


@router.post("/buildings/{building_id}/offboarding/close")
def offboarding_close(building: Building = Depends(building_of), form: FormData = Depends(form_of),
                      user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    """The closing itself runs every night on the end date (job anonymize_closed_buildings). This
    button is for the case that the end date has come and the job did not run."""
    target = base(building.id, "/offboarding")
    if not md.flag(form.get("confirm")):
        return redirect(target, err="כדי לסגור את הבניין יש לסמן את תיבת האישור. דבר לא בוצע.")
    if building.status != BuildingStatus.OFFBOARDING or building.end_date is None or building.end_date > local_today():
        return redirect(target, err="אפשר לסגור רק בניין שיום השירות האחרון שלו כבר הגיע.")
    try:
        lifecycle.close_building(db, building.id)
    except (lifecycle.LifecycleError, BillingError) as exc:
        db.rollback()
        return redirect(target, err=routes_committee.explain(exc))
    db.commit()
    return redirect(target, ok="הבניין נסגר: החיובים הקבועים בוטלו, וחבילת המסירה נשלחה לחברי הנציגות.")


# =============================================================================================
# Committee
# =============================================================================================
def member_of(db: Session, member_id: int, building_id: int) -> CommitteeMember:
    member = db.get(CommitteeMember, member_id)
    if member is None or member.building_id != building_id:
        raise HTTPException(status_code=404, detail="חבר הנציגות לא נמצא בבניין הזה")
    return member


@router.get("/buildings/{building_id}/committee", response_class=HTMLResponse)
def committee_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                   db: Session = Depends(get_db)) -> HTMLResponse:
    members = md.committee_members(db, building.id)
    member_ids = {m.person_id for m in members}
    candidates = [row["person"] for row in md.building_people(db, building.id)
                  if row["current"] and row["person"].id not in member_ids and row["person"].phone_e164]
    return page(request, "setup/committee.html", user, building, db, title="חברי הנציגות", members=members,
                candidates=candidates, approvers=sum(1 for m in members if m.can_approve),
                roles=["chair", "treasurer", "member"])


@router.post("/buildings/{building_id}/committee")
def committee_add(building: Building = Depends(building_of), form: FormData = Depends(form_of),
                  user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    return done(db, base(building.id, "/committee"), lambda: md.add_committee_member(db, building, dict(form)),
                lambda result: (f"{result[0].person.full_name} נוסף/ה לנציגות. הכניסה ללוח הבקרה היא בקוד שנשלח לוואטסאפ שלו/ה. "
                                + result[1]).strip())


@router.post("/buildings/{building_id}/committee/{member_id}")
def committee_save(member_id: int, building: Building = Depends(building_of), form: FormData = Depends(form_of),
                   user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    member = member_of(db, member_id, building.id)
    return done(db, base(building.id, "/committee"), lambda: md.update_committee_member(db, building, member, dict(form)),
                "התפקיד וההרשאות נשמרו.")


@router.post("/buildings/{building_id}/committee/{member_id}/remove")
def committee_remove(member_id: int, building: Building = Depends(building_of), form: FormData = Depends(form_of),
                     user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    member = member_of(db, member_id, building.id)
    name = member.person.full_name
    if not md.flag(form.get("confirm")):
        return redirect(base(building.id, "/committee"), err="כדי להסיר חבר נציגות יש לסמן את תיבת האישור.")
    return done(db, base(building.id, "/committee"), lambda: md.remove_committee_member(db, building, member),
                lambda result: f"{name} הוסר/ה מהנציגות." + (" הכניסות הפתוחות שלו/ה ללוח הבקרה נותקו." if result["sessions_revoked"] else ""))


# =============================================================================================
# Vendors of a building: default vendor, on-call order, service contract
# =============================================================================================
def vendor_link_of(db: Session, link_id: int, building_id: int) -> BuildingVendor:
    link = db.get(BuildingVendor, link_id)
    if link is None or link.building_id != building_id:
        raise HTTPException(status_code=404, detail="השיוך לא נמצא בבניין הזה")
    return link


@router.get("/buildings/{building_id}/vendors", response_class=HTMLResponse)
def building_vendors_page(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                          db: Session = Depends(get_db)) -> HTMLResponse:
    links = md.building_vendor_links(db, building.id)
    all_vendors = list(db.scalars(select(Vendor).where(Vendor.active.is_(True)).order_by(Vendor.trade, Vendor.name)))
    return page(request, "setup/building_vendors.html", user, building, db, title="ספקים וכוננים", links=links,
                all_vendors=all_vendors, trades=[t.value for t in Trade], gaps=md.on_call_gaps(db, building.id),
                plain=md._plain, today=local_today())


@router.post("/buildings/{building_id}/vendors")
def building_vendor_add(building: Building = Depends(building_of), form: FormData = Depends(form_of),
                        user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    return done(db, base(building.id, "/vendors"), lambda: md.save_building_vendor(db, building, None, dict(form)),
                lambda link: f"{link.vendor.name} שויך לבניין.")


@router.post("/buildings/{building_id}/vendors/{link_id}")
def building_vendor_save(link_id: int, building: Building = Depends(building_of), form: FormData = Depends(form_of),
                         user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    link = vendor_link_of(db, link_id, building.id)
    return done(db, base(building.id, "/vendors"), lambda: md.save_building_vendor(db, building, link, dict(form)), "השיוך נשמר.")


@router.post("/buildings/{building_id}/vendors/{link_id}/remove")
def building_vendor_remove(link_id: int, building: Building = Depends(building_of), user: CurrentUser = Depends(require_admin),
                           db: Session = Depends(get_db)) -> Response:
    link = vendor_link_of(db, link_id, building.id)
    name = link.vendor.name
    return done(db, base(building.id, "/vendors"), lambda: md.remove_building_vendor(db, building, link),
                lambda tasks: f"השיוך של {name} לבניין הוסר." + (
                    f" {tasks} משימות תקופתיות נשארו בלי ספק קבוע; אפשר לבחור להן ספק במסך המשימות." if tasks else ""))


# =============================================================================================
# The vendor's own record
# =============================================================================================
def vendor_of(db: Session, vendor_id: int) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise HTTPException(status_code=404, detail="הספק לא נמצא")
    return vendor


def vendor_form(request: Request, user: CurrentUser, db: Session, vendor: Vendor | None, *, values: dict | None = None,
                error: str | None = None, status: int = 200) -> HTMLResponse:
    names = {b.id: b.name for b in db.scalars(select(Building))}
    links = list(db.scalars(select(BuildingVendor).where(BuildingVendor.vendor_id == vendor.id))) if vendor is not None else []
    return routes_admin.page(request, "setup/vendor_form.html", user, db, title=vendor.name if vendor else "ספק חדש",
                             vendor=vendor, values=values if values is not None else md.vendor_form_values(vendor), error=error,
                             status=status, trades=[t.value for t in Trade], links=links, building_names=names, today=local_today())


def _typed_vendor(form: FormData) -> dict:
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    values["available_shabbat_holidays"] = md.flag(form.get("available_shabbat_holidays"))
    return values


@router.get("/vendors/new", response_class=HTMLResponse)
def vendor_new(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    return vendor_form(request, user, db, None)


@router.post("/vendors/new")
def vendor_create(request: Request, form: FormData = Depends(form_of), user: CurrentUser = Depends(require_admin),
                  db: Session = Depends(get_db)) -> Response:
    try:
        vendor, note = md.save_vendor(db, None, dict(form))
    except MasterDataError as exc:
        db.rollback()
        return vendor_form(request, user, db, None, values=_typed_vendor(form), error=str(exc), status=422)
    db.commit()
    return redirect(f"/admin/vendors/{vendor.id}", ok=("הספק נוסף. כדי שיקבל עבודה משייכים אותו לבניין במסך \"ספקים וכוננים\" של הבניין. " + note).strip())


@router.get("/vendors/{vendor_id}", response_class=HTMLResponse)
def vendor_edit(request: Request, vendor_id: int, user: CurrentUser = Depends(require_admin),
                db: Session = Depends(get_db)) -> HTMLResponse:
    return vendor_form(request, user, db, vendor_of(db, vendor_id))


@router.post("/vendors/{vendor_id}")
def vendor_save(request: Request, vendor_id: int, form: FormData = Depends(form_of), user: CurrentUser = Depends(require_admin),
                db: Session = Depends(get_db)) -> Response:
    vendor = vendor_of(db, vendor_id)
    try:
        _vendor, note = md.save_vendor(db, vendor, dict(form))
    except MasterDataError as exc:
        db.rollback()
        return vendor_form(request, user, db, db.get(Vendor, vendor_id), values=_typed_vendor(form), error=str(exc), status=422)
    db.commit()
    return redirect(f"/admin/vendors/{vendor_id}", ok=("פרטי הספק נשמרו. " + note).strip())


@router.post("/vendors/{vendor_id}/active")
def vendor_active(vendor_id: int, form: FormData = Depends(form_of), user: CurrentUser = Depends(require_admin),
                  db: Session = Depends(get_db)) -> Response:
    vendor = vendor_of(db, vendor_id)
    activate_it = str(form.get("active") or "") == "1"

    def message(result: dict) -> str:
        if activate_it:
            return "הספק הופעל מחדש."
        text = "הספק הושבת: לא ישובץ לקריאות ולא יקבל קריאות חירום."
        if result["buildings"]:
            text += " הוא רשום כספק קבוע או ככונן בבניינים: " + ", ".join(result["buildings"]) + ". כדאי לשבץ שם ספק אחר."
        return text

    return done(db, f"/admin/vendors/{vendor_id}", lambda: md.set_vendor_active(db, vendor, activate_it), message)
