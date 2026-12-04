"""Master-data screens of one building (package 9): /dashboard/{building_id}/setup/...

Units, the people in them, and recurring maintenance tasks. Created with
auth.building_router(), like every committee screen: a committee member of another
building, an apartment owner and an anonymous caller never get in (tests/core/test_isolation.py).

Who may write (the reading pages are open to the committee of the building and the admin):

    add a unit, change its number or area, take it out of use      the company owner (admin)
    change a unit's monthly fee                                    admin, or a committee member who may approve
    floor and notes of a unit; people: add, edit, move out,        any committee member of the building, and the admin
        swap a tenant, choose who pays                             (a person who is a committee member, the company's
                                                                   own user, or tied to another building: admin only)
    recurring tasks: add, edit, pause, resume                      any committee member of the building, and the admin

The admin-only screens of a building (details, committee, vendors, activation, offboarding)
live under /admin/buildings/{building_id}/... in routes_admin_setup.py.

The rules themselves are in app/dashboard/masterdata.py; this module checks who is asking,
that the record belongs to the building in the path, and shows the result.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.billing import common, payments, recurring
from app.core import audit
from app.core.auth import CurrentUser, building_router, get_current_user
from app.core.db import get_db
from app.core.models import (
    Building,
    BuildingStatus,
    BuildingVendor,
    FeeMethod,
    Person,
    RecurringTask,
    Trade,
    Unit,
    UnitPerson,
)
from app.core.timeutil import local_today
from app.dashboard import masterdata as md
from app.dashboard.masterdata import MasterDataError
from app.dashboard.routes_committee import building_of, own, page, unit_of, url
from app.dashboard.web import redirect
from app.dispatch import recurring as recurring_tasks

router = building_router("/dashboard", tags=["setup"])

ADMIN_ONLY = "הפעולה הזאת שמורה למנהל החברה."
APPROVER_ONLY = "שינוי התשלום החודשי שמור לחבר נציגות שרשאי לאשר הוצאות, ולמנהל החברה."


async def form_of(request: Request) -> FormData:
    """The submitted form. Every field is optional here: the checks are done in
    masterdata, which answers in Hebrew, so a missing field never becomes a bare 422."""
    return await request.form()


def admin_only(user: CurrentUser) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_ONLY)


def can_change_fee(db: Session, user: CurrentUser, building_id: int) -> bool:
    return user.is_admin or common.is_committee_approver(db, building_id, user.person_id)


def setup_url(building_id: int, tail: str = "") -> str:
    return url(building_id, "/setup" + tail)


def person_of(db: Session, person_id: int, building_id: int) -> Person:
    person = db.get(Person, person_id)
    if person is None or not md.person_in_building(db, person.id, building_id):
        raise HTTPException(status_code=404, detail="האדם לא נמצא בבניין הזה")
    return person


def link_of(db: Session, link_id: int, unit: Unit) -> UnitPerson:
    link = db.get(UnitPerson, link_id)
    if link is None or link.unit_id != unit.id:
        raise HTTPException(status_code=404, detail="הרשומה לא נמצאה בדירה הזאת")
    return link


def welcome_new_person(db: Session, building: Building, person: Person) -> bool:
    """A person added after the building went live gets the opening message with the privacy
    notice (plan 4.1 step 10, 2.6), once. Before activation nothing is sent: activation sends it."""
    if building.status != BuildingStatus.ACTIVE or not person.phone_e164:
        return False
    from app.dashboard import lifecycle

    return lifecycle.send_welcome(db, building.id, only_person_ids={person.id}) > 0


def done(db: Session, target: str, action, ok) -> Response:
    """Run a write. MasterDataError: nothing is kept and the sentence is shown on the page."""
    try:
        result = action()
    except MasterDataError as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    db.commit()
    return redirect(target, ok=ok(result) if callable(ok) else ok)


# =============================================================================================
# The hub
# =============================================================================================
@router.get("/setup", response_class=HTMLResponse)
def setup_home(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
               db: Session = Depends(get_db)) -> HTMLResponse:
    units = md._units(db, building.id)
    tasks = list(db.scalars(select(RecurringTask).where(RecurringTask.building_id == building.id)))
    return page(request, "setup/hub.html", user, building, db, title="ניהול הבניין",
                units_in_use=sum(1 for u in units if u.active), units_out=sum(1 for u in units if not u.active),
                people_count=sum(1 for row in md.building_people(db, building.id) if row["current"]),
                tasks_count=len(tasks), tasks_paused=sum(1 for t in tasks if t.paused),
                committee=md.committee_members(db, building.id),
                vendor_links=len(md.building_vendor_links(db, building.id)), on_call_gaps=md.on_call_gaps(db, building.id))


# =============================================================================================
# Units
# =============================================================================================
@router.get("/setup/units", response_class=HTMLResponse)
def setup_units(request: Request, page_no: int | None = Query(None, alias="page", ge=1, le=100_000), building: Building = Depends(building_of),
                user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    rows = []
    for unit in md._units(db, building.id):
        links = md.active_links(db, unit.id)
        rows.append({"unit": unit, "owners": [link for link in links if link.role.value == "owner"],
                     "tenants": [link for link in links if link.role.value == "tenant"]})
    return page(request, "setup/units.html", user, building, db, title="דירות ואנשים", pager=md.paginate(rows, page_no),
                by_area=building.fee_method == FeeMethod.BY_AREA,
                onboarding=building.status in (BuildingStatus.LEAD, BuildingStatus.ONBOARDING))


@router.post("/setup/units")
def setup_unit_add(building_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                   user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    admin_only(user)
    try:
        unit = md.add_unit(db, building, dict(form), by_admin=True)
    except MasterDataError as exc:
        db.rollback()
        return redirect(setup_url(building_id, "/units"), err=str(exc))
    db.commit()
    note = ("הדירה תחויב החל מהחיוב החודשי הבא; לחודש הנוכחי לא נוצר חיוב." if building.status == BuildingStatus.ACTIVE
            else "החיובים ייווצרו כשהבניין יופעל.")
    return redirect(setup_url(building_id, f"/units/{unit.id}"), ok=f"דירה {unit.number} נוספה. {note}")


@router.get("/setup/units/{unit_id}", response_class=HTMLResponse)
def setup_unit(request: Request, unit_id: int, building: Building = Depends(building_of),
               user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    unit = unit_of(db, unit_id, building.id)
    links = md.active_links(db, unit.id)
    people = [{"link": link, "person": link.person,
               "lock": None if user.is_admin else md.person_lock(db, link.person, building.id)} for link in links]
    balance = payments.unit_balance(db, unit.id)
    audit.record(db, action="unit_setup_viewed", entity="units", entity_id=unit.id, building_id=building.id)
    db.commit()
    today = local_today()
    return page(request, "setup/unit.html", user, building, db, title=f"עריכת דירה {unit.number}", unit=unit, people=people,
                past=md.past_links(db, unit.id), balance=balance, month_charge=md.current_month_charge(db, unit),
                mandate=recurring.active_mandate(db, unit.id), by_area=building.fee_method == FeeMethod.BY_AREA,
                can_fee=can_change_fee(db, user, building.id), today=today, yesterday=today.fromordinal(today.toordinal() - 1),
                has_tenant=any(link.role.value == "tenant" for link in links),
                onboarding=building.status in (BuildingStatus.LEAD, BuildingStatus.ONBOARDING),
                fee_plain=md._plain(unit.monthly_fee_agorot), opening_plain=md._plain(unit.opening_balance_agorot))


@router.post("/setup/units/{unit_id}")
def setup_unit_save(building_id: int, unit_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                    user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building_id)
    return done(db, setup_url(building_id, f"/units/{unit_id}"),
                lambda: md.update_unit(db, building, unit, dict(form), by_admin=user.is_admin), "פרטי הדירה נשמרו.")


@router.post("/setup/units/{unit_id}/fee")
def setup_unit_fee(building_id: int, unit_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                   user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    if not can_change_fee(db, user, building_id):
        raise HTTPException(status_code=403, detail=APPROVER_ONLY)
    unit = unit_of(db, unit_id, building_id)

    def message(result: tuple[int, int]) -> str:
        old, new = result
        text = f"התשלום החודשי של דירה {unit.number} שונה מ-{common.ils(old)} ₪ ל-{common.ils(new)} ₪. "
        if md.current_month_charge(db, unit) is not None:
            return text + "החיוב של החודש הנוכחי כבר נוצר ואינו משתנה; הסכום החדש יחול מהחיוב הבא. חיובים קודמים לא שונו."
        return text + "הסכום החדש יחול מהחיוב הבא שייווצר. חיובים קודמים לא שונו."

    return done(db, setup_url(building_id, f"/units/{unit_id}"),
                lambda: md.change_monthly_fee(db, building, unit, form.get("monthly_fee"), form.get("reason")), message)


@router.post("/setup/units/{unit_id}/deactivate")
def setup_unit_deactivate(building_id: int, unit_id: int, form: FormData = Depends(form_of),
                          building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                          db: Session = Depends(get_db)) -> Response:
    admin_only(user)
    unit = unit_of(db, unit_id, building_id)
    target = setup_url(building_id, f"/units/{unit_id}")
    if not md.flag(form.get("confirm")):
        return redirect(target, err="כדי להוציא דירה משימוש יש לסמן את תיבת האישור.")

    def message(result: dict) -> str:
        text = f"דירה {unit.number} הוצאה משימוש: לא ייווצרו לה חיובים חדשים. הכרטסת וההיסטוריה שלה נשמרו."
        if result["mandate_cancelled"]:
            text += " החיוב הקבוע בכרטיס האשראי של הדירה בוטל."
        return text + f" דירות בשימוש בבניין: {result['units_in_use']}."

    return done(db, target, lambda: md.deactivate_unit(db, building, unit, form.get("reason")), message)


@router.post("/setup/units/{unit_id}/reactivate")
def setup_unit_reactivate(building_id: int, unit_id: int, building: Building = Depends(building_of),
                          user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    admin_only(user)
    unit = unit_of(db, unit_id, building_id)
    return done(db, setup_url(building_id, f"/units/{unit_id}"), lambda: md.reactivate_unit(db, building, unit),
                f"דירה {unit.number} חזרה לשימוש ותחויב החל מהחיוב החודשי הבא.")


# ---- the people of a unit ---------------------------------------------------------------------
@router.post("/setup/units/{unit_id}/people")
def setup_unit_person_add(building_id: int, unit_id: int, form: FormData = Depends(form_of),
                          building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                          db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building_id)
    target = setup_url(building_id, f"/units/{unit_id}")
    try:
        link, note = md.add_unit_person(db, building, unit, dict(form), by_admin=user.is_admin)
        welcomed = welcome_new_person(db, building, link.person)
    except MasterDataError as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    db.commit()
    text = f"{link.person.full_name} נרשם/ה בדירה {unit.number}."
    if welcomed:
        text += " נשלחה אליו/ה הודעת הפתיחה עם יידוע הפרטיות."
    return redirect(target, ok=(text + " " + note).strip())


@router.post("/setup/units/{unit_id}/people/{link_id}/end")
def setup_unit_person_end(building_id: int, unit_id: int, link_id: int, form: FormData = Depends(form_of),
                          building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                          db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building_id)
    link = link_of(db, link_id, unit)
    name = link.person.full_name

    def message(result: dict) -> str:
        text = f"{name} כבר לא רשום/ה בדירה {unit.number}. הרישום נשמר בהיסטוריית הדירה."
        if result["mandate_cancelled"]:
            text += " החיוב הקבוע בכרטיס האשראי שלו/ה בוטל."
        if result["balance"] > 0:
            text += f" החוב הפתוח ({common.ils(result['balance'])} ₪) נשאר על הדירה."
        return text

    return done(db, setup_url(building_id, f"/units/{unit_id}"),
                lambda: md.end_unit_link(db, building, unit, link, form.get("last_day")), message)


@router.post("/setup/units/{unit_id}/tenant-swap")
def setup_unit_tenant_swap(building_id: int, unit_id: int, form: FormData = Depends(form_of),
                           building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                           db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building_id)
    target = setup_url(building_id, f"/units/{unit_id}")
    try:
        result = md.swap_tenant(db, building, unit, dict(form), by_admin=user.is_admin)
        welcomed = welcome_new_person(db, building, result["link"].person)
    except MasterDataError as exc:
        db.rollback()
        return redirect(target, err=str(exc))
    db.commit()
    text = f"השוכר/ת הוחלפ/ה: {result['link'].person.full_name} רשום/ה עכשיו בדירה {unit.number}. "
    text += (f"החוב הפתוח של הדירה ({common.ils(result['balance'])} ₪) נשאר על הדירה." if result["balance"] > 0
             else "יתרת הדירה לא השתנתה.")
    if result["mandate_cancelled"]:
        text += " החיוב הקבוע בכרטיס האשראי של השוכר היוצא בוטל."
    if welcomed:
        text += " לשוכר החדש נשלחה הודעת הפתיחה עם יידוע הפרטיות."
    return redirect(target, ok=(text + " " + result["note"]).strip())


@router.post("/setup/units/{unit_id}/payer")
def setup_unit_payer(building_id: int, unit_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                     user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    unit = unit_of(db, unit_id, building_id)
    raw = str(form.get("link_id") or "")
    return done(db, setup_url(building_id, f"/units/{unit_id}"),
                lambda: md.set_payer(db, building, unit, int(raw) if raw.isdigit() else 0),
                lambda link: f"מעכשיו בקשות התשלום של דירה {unit.number} נשלחות אל {link.person.full_name}.")


# =============================================================================================
# People
# =============================================================================================
@router.get("/setup/people", response_class=HTMLResponse)
def setup_people(request: Request, q: str = "", page_no: int | None = Query(None, alias="page", ge=1, le=100_000), building: Building = Depends(building_of),
                 user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    rows = md.building_people(db, building.id, q[:100])
    return page(request, "setup/people.html", user, building, db, title="אנשים", pager=md.paginate(rows, page_no), q=q[:100])


@router.get("/setup/people/{person_id}", response_class=HTMLResponse)
def setup_person(request: Request, person_id: int, building: Building = Depends(building_of),
                 user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> HTMLResponse:
    person = person_of(db, person_id, building.id)
    row = next((r for r in md.building_people(db, building.id) if r["person"].id == person.id), None)
    return page(request, "setup/person.html", user, building, db, title=person.full_name, person=person,
                links=row["links"] if row else [], member=row["committee"] if row else None,
                lock=None if user.is_admin else md.person_lock(db, person, building.id))


@router.post("/setup/people/{person_id}")
def setup_person_save(building_id: int, person_id: int, form: FormData = Depends(form_of),
                      user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    person = person_of(db, person_id, building_id)
    if not user.is_admin:
        lock = md.person_lock(db, person, building_id)
        if lock is not None:
            raise HTTPException(status_code=403, detail=lock)
    own_record = person.id == user.person_id

    def message(result: dict) -> str:
        if not result["changed"]:
            return "לא היה מה לשנות."
        text = "הפרטים נשמרו."
        if result["phone_changed"]:
            text += " מספר הטלפון הוחלף: מעכשיו הזיהוי בוואטסאפ והכניסה למערכת הם לפי המספר החדש."
        if result["sessions_revoked"]:
            text += " הכניסות הפתוחות של האדם הזה ללוח הבקרה נותקו."
        return text

    target = "/login" if own_record else setup_url(building_id, f"/people/{person_id}")
    try:
        result = md.update_person(db, person, building_id, dict(form))
    except MasterDataError as exc:
        db.rollback()
        return redirect(setup_url(building_id, f"/people/{person_id}"), err=str(exc))
    db.commit()
    if own_record and not result["sessions_revoked"]:
        target = setup_url(building_id, f"/people/{person_id}")
    return redirect(target, ok=message(result))


# =============================================================================================
# Recurring maintenance tasks
# =============================================================================================
def task_of(db: Session, task_id: int, building_id: int) -> RecurringTask:
    return own(db, RecurringTask, task_id, building_id, "המשימה")


@router.get("/setup/tasks", response_class=HTMLResponse)
def setup_tasks(request: Request, building: Building = Depends(building_of), user: CurrentUser = Depends(get_current_user),
                db: Session = Depends(get_db)) -> HTMLResponse:
    vendors = {}
    for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building.id)):
        vendors[link.vendor_id] = link.vendor
    rows = []
    for task in db.scalars(select(RecurringTask).where(RecurringTask.building_id == building.id).order_by(RecurringTask.id)):
        ticket = recurring_tasks.open_ticket_of(db, task)
        rows.append({"task": task, "rule": md.rule_he(task.rrule), "parts": md.rule_parts(task.rrule),
                     "vendor": vendors.get(task.vendor_id), "open_ticket": ticket})
    return page(request, "setup/tasks.html", user, building, db, title="משימות תקופתיות", rows=rows,
                vendors=sorted(vendors.values(), key=lambda v: v.name), trades=[t.value for t in Trade],
                day_codes=md.DAY_CODES, day_he=md.DAY_HE, today=local_today(), active=building.status in common.BILLABLE_STATUSES)


@router.post("/setup/tasks")
def setup_task_add(building_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                   user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    return done(db, setup_url(building_id, "/tasks"),
                lambda: md.save_task(db, building, None, dict(form), form.getlist("days")),
                lambda task: f"המשימה \"{task.title}\" נוספה. הקריאה הראשונה תיפתח בבוקר המועד שנקבע.")


@router.post("/setup/tasks/{task_id}")
def setup_task_save(building_id: int, task_id: int, form: FormData = Depends(form_of), building: Building = Depends(building_of),
                    user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    task = task_of(db, task_id, building_id)
    return done(db, setup_url(building_id, "/tasks"),
                lambda: md.save_task(db, building, task, dict(form), form.getlist("days")), "המשימה נשמרה.")


@router.post("/setup/tasks/{task_id}/pause")
def setup_task_pause(building_id: int, task_id: int, building: Building = Depends(building_of),
                     user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    task = task_of(db, task_id, building_id)
    return done(db, setup_url(building_id, "/tasks"), lambda: md.pause_task(db, building, task),
                "המשימה הושהתה: לא ייפתחו לה קריאות חדשות עד שתחודש. קריאה שכבר פתוחה אינה מתבטלת.")


@router.post("/setup/tasks/{task_id}/resume")
def setup_task_resume(building_id: int, task_id: int, building: Building = Depends(building_of),
                      user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    from app.dashboard.web import fmt_date

    task = task_of(db, task_id, building_id)
    return done(db, setup_url(building_id, "/tasks"), lambda: md.resume_task(db, building, task),
                lambda resumed: f"המשימה חודשה. המועד הבא: {fmt_date(resumed.next_due)}.")
