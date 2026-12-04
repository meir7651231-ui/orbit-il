"""The inspection calendar (package 10): periodic inspections that a law, a standard or
the supplier requires, per building.

NOT A GUARANTEE OF COMPLIANCE, and worded accordingly everywhere. The catalogue below is
the research document's list with its sources; NO entry was verified by a lawyer
(verified_by_lawyer is False on all of them, and the screen says so). "valid" on the screen
means only "the date a person entered is not yet older than the interval".

Open legal question, recorded for the lawyer (runbook chapter 9): the fire commission's 2019
document defines an "אחראי" for maintaining fire-safety arrangements and excludes a VOLUNTEER
committee of a residential building; a PAID management company is not excluded. Whether the
company becomes that "אחראי" by offering this calendar is not known.

Built on the existing recurring tasks (app.dispatch.recurring), not next to them:
  - an inspection with a known next due date owns one row in recurring_tasks. Its next_due is
    the day the ticket should OPEN (INSPECTION_OPEN_DAYS before the inspection is due), so the
    existing job recurring_tasks_open opens the ticket and the existing triage sends it to the
    contract vendor or through quotes and approval;
  - what this module adds is what recurring tasks do not know: the date of the last
    inspection AS A PERSON ENTERED IT, the certificate, and the status.

The one rule that matters: closing the ticket does NOT make an inspection valid. Only
record_done(), called with a date that a signed-in person typed (and, normally, the
certificate file), moves last_done_on and next_due. Until then the inspection stays due or
overdue, its recurring task is paused so it cannot drift, and the calendar asks for the
certificate. A building with no dates entered shows "unknown" for everything.

Daily job inspection_calendar_watch (07:15), each step once per inspection and due date:
  remind       INSPECTION_REMIND_DAYS before the due date: the committee and the tradesperson
  certificate  when the inspection's ticket was reported done: ask for the certificate
  overdue      the day after the due date with no new date: the committee and the owner
  unknown      once per building per quarter: "N inspections have no date"
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common
from app.core import audit, scheduler
from app.core.config import get_settings
from app.core.models import (
    Building,
    BuildingInspection,
    InspectionRecord,
    RecurringTask,
    Ticket,
    TicketStatus,
    Vendor,
)
from app.core.timeutil import ensure_utc, format_date, to_local, utcnow
from app.dispatch import recurring, tickets
from app.foresight import notify


@dataclass(frozen=True)
class InspectionType:
    key: str
    title: str
    interval_months: int
    trade: str
    source: str                         # what the interval is based on, as the research document found it
    source_url: str | None
    confidence: str                     # the research document's own confidence in the source
    who: str                            # who performs it
    note: str = ""
    needs_elevator: bool = False
    default_applicable: bool = True
    verified_by_lawyer: bool = False    # no entry is verified. Changed only after the lawyer answered


CATALOGUE: tuple[InspectionType, ...] = (
    InspectionType(
        "elevator_examiner", "בדיקת בודק מוסמך למעלית", 6, "elevator",
        "פקודת הבטיחות בעבודה; נוהל חברות שירות למעליות של מפקח העבודה הראשי (5.1.2015)",
        "https://www.gov.il/blobFolder/guide/job-training-elevators/he/safety-and-health_pics_ElevatorServiceCompanyProcedure.pdf",
        "גבוה לנוהל; נוסח סעיף הפקודה עצמו לא נקרא", "בודק מוסמך, בתיאום עם חברת שירות המעליות", needs_elevator=True),
    InspectionType(
        "fire_extinguishers", "בדיקה שנתית של מטפים, גלגלונים וברזי כיבוי", 12, "other",
        "מסמך נציבות הכבאות \"תחזוקת סידורי בטיחות אש\" (13.6.2019), ת\"י 129. המסמך מוגדר \"פעולות מומלצות עד להתקנת תקנות\"",
        "https://www.gov.il/BlobFolder/reports/maintenance_fire_safety_arrangments/he/fire_sfety_arrangments_in%20buildings2019.pdf",
        "גבוה למסמך; בינוני לתוקפו היום", "חברת אחזקת ציוד כיבוי מוסמכת"),
    InspectionType(
        "fire_detection", "בדיקה שנתית של מערכת גילוי האש", 12, "other",
        "מסמך נציבות הכבאות (13.6.2019), ת\"י 1220 חלק 11. \"פעולות מומלצות עד להתקנת תקנות\"",
        "https://www.gov.il/BlobFolder/reports/maintenance_fire_safety_arrangments/he/fire_sfety_arrangments_in%20buildings2019.pdf",
        "גבוה למסמך; בינוני לתוקפו היום", "חברת האחזקה המוסמכת של המערכת", note="רק אם מותקנת בבניין מערכת גילוי אש."),
    InspectionType(
        "sprinklers_pumps", "בדיקה שנתית של ספרינקלרים ומשאבות כיבוי", 12, "other",
        "מסמך נציבות הכבאות (13.6.2019), ת\"י 1928. \"פעולות מומלצות עד להתקנת תקנות\"",
        "https://www.gov.il/BlobFolder/reports/maintenance_fire_safety_arrangments/he/fire_sfety_arrangments_in%20buildings2019.pdf",
        "גבוה למסמך; בינוני לתוקפו היום", "חברת אחזקה מוסמכת", note="רק אם מותקנים בבניין.", default_applicable=False),
    InspectionType(
        "smoke_fans_generator", "בדיקה דו־שנתית של מפוחי שחרור עשן, דיחוס וגנרטור", 24, "other",
        "מסמך נציבות הכבאות (13.6.2019). \"פעולות מומלצות עד להתקנת תקנות\"",
        "https://www.gov.il/BlobFolder/reports/maintenance_fire_safety_arrangments/he/fire_sfety_arrangments_in%20buildings2019.pdf",
        "גבוה למסמך; בינוני לתוקפו היום", "חברת אחזקה מוסמכת", note="רק אם מותקנים בבניין.", default_applicable=False),
    InspectionType(
        "gas_system", "בדיקה תקופתית של מערכת הגז בידי ספק הגז", 60, "other",
        "חוק הגז הפחמימני המעובה, התשפ\"א-2020, סעיף 25: ספק הגז מבצע בדיקה תקופתית לפחות פעם בחמש שנים; הצרכן חייב לאפשר גישה",
        "https://www.gov.il/BlobFolder/legalinfo/lpg_law_2020/he/2880.pdf", "גבוה", "ספק הגז של הבניין (החובה עליו)",
        note="רושמים מתי הספק בדק לאחרונה. אם אין גז מרכזי בבניין: לא רלוונטי."),
    InspectionType(
        "backflow_preventer", "בדיקה שנתית של מז\"ח (מונע זרימה חוזרת)", 12, "plumbing",
        "תקנות בריאות העם (התקנת מכשיר מונע זרימת מים חוזרת), התשנ\"ב-1992: בדיקה שנתית בידי מתקין מוסמך ודיווח",
        "https://www.gov.il/he/service/reporting_test_fixture_to_prevent_backflow",
        "בינוני: התקנות חלות על \"בעל עסק\"; תחולה על בניין מגורים לפי תקציר דף שירות ממשלתי בלבד", "מתקין מז\"ח מוסמך",
        note="רק אם מותקן מז\"ח בבניין.", default_applicable=False),
    InspectionType(
        "electrical_inspection", "בדיקת מתקן החשמל המשותף בידי חשמלאי בודק", 60, "electric",
        "לא נמצא במחקר מקור שקובע מרווח לבדיקה תקופתית של מתקן החשמל ברכוש המשותף. המרווח (5 שנים) הוא הנחת עבודה בלבד",
        None, "לא אומת", "חשמלאי בודק מורשה", note="המרווח והחובה עצמה טעונים בירור מול עורך הדין וחשמלאי בודק.",
        default_applicable=False),
    InspectionType(
        "water_tank_cleaning", "ניקוי וחיטוי מאגר המים", 12, "plumbing",
        "חובה תקופתית למאגר בבניין מגורים לא אומתה: \"פעם בשנה\" הופיע רק באתר מסחרי. תקנות בריאות העם (איכות מי שתייה) 2013 מחייבות את ספק המים",
        "https://he.wikisource.org/wiki/תקנות_בריאות_העם_(איכותם_התברואית_של_מי_שתייה_ומיתקני_מי_שתייה)",
        "נמוך", "חברה לניקוי מאגרים", note="רק אם יש בבניין מאגר מים.", default_applicable=False),
)
TYPES: dict[str, InspectionType] = {t.key: t for t in CATALOGUE}
TASK_PREFIX = "בדיקה תקופתית: "


class InspectionError(ValueError):
    """Shown to the person as it is (Hebrew)."""


def add_months(day: date, months: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    year, month = index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def interval_of(row: BuildingInspection) -> int:
    return row.interval_months or TYPES[row.type_key].interval_months


def ensure(db: Session, building: Building) -> list[BuildingInspection]:
    """The building's rows, one per catalogue type, created on first use with no dates."""
    rows = {r.type_key: r for r in db.scalars(select(BuildingInspection).where(BuildingInspection.building_id == building.id))}
    for kind in CATALOGUE:
        if kind.key not in rows:
            applicable = kind.default_applicable and (building.has_elevator or not kind.needs_elevator)
            row = BuildingInspection(building_id=building.id, type_key=kind.key, applicable=applicable)
            db.add(row)
            rows[kind.key] = row
    db.flush()
    return [rows[kind.key] for kind in CATALOGUE]


def status_of(row: BuildingInspection, today: date) -> str:
    """valid | due_soon | overdue | unknown | not_applicable. Never "valid" without a date a person entered."""
    if not row.applicable:
        return "not_applicable"
    if row.last_done_on is None or row.next_due is None:
        return "unknown"
    if row.next_due < today:
        return "overdue"
    if row.next_due <= today + timedelta(days=get_settings().INSPECTION_REMIND_DAYS):
        return "due_soon"
    return "valid"


def calendar_of(db: Session, building: Building, today: date | None = None) -> list[dict]:
    """The calendar for the screen, the 3D building and the monthly report."""
    today = today or to_local(utcnow()).date()
    out = []
    for row in ensure(db, building):
        kind = TYPES[row.type_key]
        task = db.get(RecurringTask, row.recurring_task_id) if row.recurring_task_id else None
        vendor = db.get(Vendor, row.vendor_id) if row.vendor_id else None
        open_ticket = recurring.open_ticket_of(db, task) if task is not None else None
        out.append({
            "inspection_id": row.id, "key": kind.key, "title": kind.title, "status": status_of(row, today),
            "applicable": row.applicable, "interval_months": interval_of(row), "default_interval_months": kind.interval_months,
            "last_done_on": row.last_done_on, "next_due": row.next_due,
            "days_left": (row.next_due - today).days if row.next_due else None,
            "has_certificate": bool(row.certificate_file_path), "certificate_file_path": row.certificate_file_path,
            "vendor_id": row.vendor_id, "vendor_name": vendor.name if vendor else None, "trade": kind.trade,
            "source": kind.source, "source_url": kind.source_url, "confidence": kind.confidence, "who": kind.who,
            "note": kind.note, "verified_by_lawyer": kind.verified_by_lawyer, "notes": row.notes,
            "open_ticket_id": open_ticket.id if open_ticket else None,
            "awaiting_certificate": row.awaiting_certificate_ticket_id is not None,
        })
    return out


def history(db: Session, inspection_id: int) -> list[InspectionRecord]:
    return list(db.scalars(select(InspectionRecord).where(InspectionRecord.inspection_id == inspection_id)
                           .order_by(InspectionRecord.done_on.desc(), InspectionRecord.id.desc())))


# ---- what a person does --------------------------------------------------------------------
def configure(db: Session, row: BuildingInspection, *, applicable: bool, interval_months: int | None, vendor_id: int | None,
              notes: str, person_id: int | None) -> BuildingInspection:
    if interval_months is not None and not 1 <= interval_months <= 120:
        raise InspectionError("המרווח בין בדיקות חייב להיות בין חודש ל-120 חודשים.")
    before = {"applicable": row.applicable, "interval_months": row.interval_months, "vendor_id": row.vendor_id}
    row.applicable, row.vendor_id, row.notes = bool(applicable), vendor_id, (notes or "").strip()[:1000] or None
    row.interval_months = interval_months if interval_months and interval_months != TYPES[row.type_key].interval_months else None
    if row.last_done_on is not None:
        row.next_due = add_months(row.last_done_on, interval_of(row))
    sync_task(db, row)
    db.flush()
    audit.record(db, action="inspection_configured", entity="building_inspections", entity_id=row.id, building_id=row.building_id,
                 actor_name=f"person:{person_id}" if person_id else None, before=before,
                 after={"applicable": row.applicable, "interval_months": row.interval_months, "vendor_id": row.vendor_id})
    return row


def record_done(db: Session, row: BuildingInspection, *, done_on: date, certificate_file_path: str | None,
                person_id: int, notes: str = "", today: date | None = None) -> InspectionRecord:
    """A person enters the date of an inspection (and its certificate). The ONLY way an
    inspection gets a date, and therefore the only way it can show as valid."""
    today = today or to_local(utcnow()).date()
    if person_id is None:
        raise InspectionError("תאריך בדיקה נרשם רק בידי אדם מזוהה.")
    if done_on > today:
        raise InspectionError("תאריך הבדיקה אינו יכול להיות בעתיד.")
    if done_on < date(1990, 1, 1):
        raise InspectionError("תאריך הבדיקה אינו סביר.")
    record = InspectionRecord(inspection_id=row.id, building_id=row.building_id, done_on=done_on,
                              certificate_file_path=certificate_file_path, ticket_id=row.awaiting_certificate_ticket_id,
                              recorded_by_person_id=person_id, notes=(notes or "").strip()[:1000] or None)
    db.add(record)
    before = {"last_done_on": row.last_done_on.isoformat() if row.last_done_on else None,
              "next_due": row.next_due.isoformat() if row.next_due else None}
    if row.last_done_on is None or done_on >= row.last_done_on:
        row.last_done_on = done_on
        row.certificate_file_path = certificate_file_path
        row.next_due = add_months(done_on, interval_of(row))
        row.awaiting_certificate_ticket_id = None
    row.applicable = True
    sync_task(db, row)
    db.flush()
    audit.record(db, action="inspection_recorded", entity="building_inspections", entity_id=row.id, building_id=row.building_id,
                 actor_name=f"person:{person_id}", before=before,
                 after={"last_done_on": row.last_done_on.isoformat(), "next_due": row.next_due.isoformat(),
                        "certificate": bool(certificate_file_path), "record_id": record.id})
    return record


def sync_task(db: Session, row: BuildingInspection) -> RecurringTask | None:
    """Keep the inspection's recurring task in step: it opens the ticket INSPECTION_OPEN_DAYS
    before the due date. No date, or not applicable: the task (if any) is paused."""
    kind = TYPES[row.type_key]
    task = db.get(RecurringTask, row.recurring_task_id) if row.recurring_task_id else None
    if not row.applicable or row.next_due is None:
        if task is not None:
            task.paused = True
        return task
    opens_on = row.next_due - timedelta(days=get_settings().INSPECTION_OPEN_DAYS)
    rule = f"FREQ=MONTHLY;INTERVAL={interval_of(row)}"
    if task is None:
        task = RecurringTask(building_id=row.building_id, title=(TASK_PREFIX + kind.title)[:200], trade=kind.trade,
                             vendor_id=row.vendor_id, rrule=rule, next_due=opens_on, paused=False)
        db.add(task)
        db.flush()
        row.recurring_task_id = task.id
    else:
        task.vendor_id, task.rrule, task.next_due, task.paused = row.vendor_id, rule, opens_on, False
    return task


# ---- the daily watch -----------------------------------------------------------------------
def _once(db: Session, key: str) -> bool:
    return scheduler.claim_in_session(db, "inspection_calendar", f"inspection:{key}")


def _latest_ticket(db: Session, task: RecurringTask | None) -> Ticket | None:
    if task is None:
        return None
    current = recurring.open_ticket_of(db, task)
    if current is not None:
        return current
    return db.get(Ticket, task.last_done_ticket_id) if task.last_done_ticket_id else None


REPORTED_DONE = (TicketStatus.DONE_BY_VENDOR, TicketStatus.VERIFIED, TicketStatus.CLOSED)


def watch(db: Session, now: datetime | None = None) -> dict:
    """Reminders, certificate requests and overdue alerts. Each fires once; safe to re-run."""
    now = ensure_utc(now or utcnow())
    today = to_local(now).date()
    settings = get_settings()
    counts = {"reminders": 0, "certificate_requests": 0, "overdue": 0, "unknown": 0}
    for building in common.billable_buildings(db):
        unknown = []
        for row in ensure(db, building):
            if not row.applicable:
                continue
            kind = TYPES[row.type_key]
            if row.last_done_on is None or row.next_due is None:
                unknown.append(kind.title)
                continue
            vendor = db.get(Vendor, row.vendor_id) if row.vendor_id else None
            task = db.get(RecurringTask, row.recurring_task_id) if row.recurring_task_id else None
            due_text = format_date(row.next_due)
            # 1. the reminder ahead of time
            if today >= row.next_due - timedelta(days=settings.INSPECTION_REMIND_DAYS) and today <= row.next_due \
                    and _once(db, f"{row.id}:{row.next_due.isoformat()}:remind"):
                days = (row.next_due - today).days
                notify.to_committee(db, building.id,
                                    f"{kind.title}: לפי התאריך שהוזן, הבדיקה הבאה אמורה להתבצע עד {due_text} (בעוד {days} ימים). "
                                    f"מבצע: {vendor.name if vendor else kind.who}. קריאה לתיאום הבדיקה תיפתח "
                                    f"{settings.INSPECTION_OPEN_DAYS} ימים לפני המועד.")
                notify.to_vendor(db, vendor, building,
                                 f"תזכורת: {kind.title} אמורה להתבצע עד {due_text}. נשמח לתאם מועד; הזמנה מסודרת תישלח בנפרד.")
                counts["reminders"] += 1
            # 2. the work was reported done: ask for the certificate. Closing a ticket proves nothing here.
            ticket = _latest_ticket(db, task)
            if ticket is not None and tickets.stage(db, ticket) in REPORTED_DONE and to_local(ticket.opened_at).date() > row.last_done_on:
                if row.awaiting_certificate_ticket_id != ticket.id:
                    row.awaiting_certificate_ticket_id = ticket.id
                if ticket.status == TicketStatus.CLOSED and task is not None and not task.paused:
                    task.paused = True              # recurring.on_ticket_closed moved next_due by the rule: hold it until a date is entered
                if _once(db, f"{row.id}:ticket:{ticket.id}:certificate"):
                    notify.to_committee(db, building.id,
                                        f"{kind.title}: בעל המקצוע דיווח שהבדיקה בוצעה (קריאה {ticket.id}). כדי שהבדיקה תירשם, יש להזין "
                                        "את תאריך הבדיקה ולהעלות את האישור במסך \"לוח בדיקות\". בלי תאריך שהוזן הבדיקה לא תסומן כמבוצעת.")
                    notify.to_vendor(db, vendor, building,
                                     f"תודה על ביצוע {kind.title} (קריאה {ticket.id}). נבקש לשלוח לנציגות את אישור הבדיקה החתום.")
                    counts["certificate_requests"] += 1
            # 3. the due date passed and nobody entered a new date
            if today > row.next_due and _once(db, f"{row.id}:{row.next_due.isoformat()}:overdue"):
                text = (f"{kind.title}: לפי התאריך שהוזן, המועד ({due_text}) עבר ולא הוזן תאריך בדיקה חדש. "
                        + ("בעל המקצוע דיווח על ביצוע; חסרים תאריך ואישור. " if row.awaiting_certificate_ticket_id else "")
                        + "יש לוודא שהבדיקה בוצעה ולהזין את התאריך והאישור במסך \"לוח בדיקות\".")
                notify.to_committee(db, building.id, text)
                notify.to_owner(db, "inspection_overdue", text, building_id=building.id,
                                detail={"inspection_id": row.id, "type": row.type_key},
                                dedupe_key=f"inspection_overdue:{row.id}:{row.next_due.isoformat()}")
                counts["overdue"] += 1
        quarter = f"{today.year}-Q{(today.month - 1) // 3 + 1}"
        if unknown and _once(db, f"building:{building.id}:unknown:{quarter}"):
            text = (f"ב-{len(unknown)} בדיקות תקופתיות לא הוזן תאריך הבדיקה האחרונה, ולכן מצבן \"לא ידוע\": "
                    + "; ".join(unknown[:6]) + ". אפשר להזין תאריכים, או לסמן בדיקה כלא רלוונטית, במסך \"לוח בדיקות\".")
            notify.to_committee(db, building.id, text)
            notify.to_owner(db, "inspection_dates_missing", text, building_id=building.id,
                            dedupe_key=f"inspection_unknown:{building.id}:{quarter}")
            counts["unknown"] += 1
    db.flush()
    return counts


def summary(db: Session, building: Building) -> dict:
    """Counts per status, for the 3D building screen and the monthly report."""
    rows = calendar_of(db, building)
    counts = {status: sum(1 for r in rows if r["status"] == status) for status in ("valid", "due_soon", "overdue", "unknown")}
    upcoming = sorted((r for r in rows if r["next_due"] and r["applicable"]), key=lambda r: r["next_due"])
    return {"counts": counts, "next": upcoming[0] if upcoming else None, "verified_by_lawyer": False}
