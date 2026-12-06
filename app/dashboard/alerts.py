"""Things somebody must notice: a bank statement that was not uploaded, scheduled jobs
that failed, debt-ladder steps that were blocked, month closes that are stuck, messages
that were not delivered; and the answer to "why can't I approve this?".

Read-only. Used by the committee overview and by the owner's screens.
"""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, ledger
from app.core import scheduler
from app.core.auth import CurrentUser
from app.core.config import get_settings
from app.core.models import (
    AuditLog,
    Building,
    CommitteeMember,
    DebtCase,
    Job,
    JobStatus,
    MonthlyReport,
    Outbox,
    OutboxStatus,
    Person,
    ReportStatus,
    Ticket,
    Unit,
    Vendor,
)
from app.core.timeutil import local_today, to_local, utcnow

# jobs-table rows that are idempotency markers of webhooks and messages, not scheduled jobs
MARKER_JOB_NAMES = {"payment_event", "voice_result", "payment_request", "collection_status", "agent_alert", "month_close_gaps",
                    "grow_charge", "morning_invoice", "welcome"}
STUCK_AFTER = timedelta(hours=1)


# ---- bank statement reminder (plan obstacle 3) ---------------------------------------------
def statement_status(db: Session, building_id: int) -> dict:
    """When was a bank statement last uploaded, and is a reminder due
    (BANK_STATEMENT_REMINDER_DAYS without an upload, or never)."""
    last = db.scalar(select(func.max(AuditLog.at)).where(AuditLog.building_id == building_id,
                                                         AuditLog.action == "bank_statement_imported"))
    days = (local_today() - to_local(last).date()).days if last else None
    limit = get_settings().BANK_STATEMENT_REMINDER_DAYS
    covered = ledger.statement_covered_through(db, building_id)
    if covered is not None and covered > local_today():     # a line dated ahead does not cover days that have not come
        covered = local_today()
    return {"last_upload_at": last, "days_since": days, "reminder": last is None or days >= limit,
            "covered_through": covered, "limit_days": limit}


# ---- approvals: who may, and why not ----------------------------------------------------------
NOT_MEMBER = ("רק חבר נציגות של הבניין שמורשה לאשר יכול לאשר כאן. "
              "מנהל החברה אינו מאשר בשם הנציגות.")
NO_APPROVE_RIGHT = "לפי רישום הנציגות אין לך הרשאת אישור. חבר נציגות מורשה אחר צריך לאשר."
OWN_UNIT = "זו דירה שלך, ולכן אינך יכול/ה לאשר בעניינה. חבר נציגות אחר צריך לאשר."
OWN_UNIT_TICKET = "הקריאה נוגעת לדירה שלך, ולכן אינך יכול/ה לאשר אותה. חבר נציגות אחר צריך לאשר."
VENDOR_IS_YOU = "הספק רשום עם מספר הטלפון שלך, ולכן אינך יכול/ה לאשר תשלום אליו. חבר נציגות אחר צריך לאשר."
NOT_SIGNATORY = "רק מורשה חתימה בחשבון הבנק של הבניין יכול לסמן שההעברות בוצעו."


def approver_block(db: Session, user: CurrentUser, building_id: int) -> str | None:
    """Why this user cannot approve anything in the building (None = may approve)."""
    member = db.scalar(select(CommitteeMember).where(CommitteeMember.building_id == building_id,
                                                     CommitteeMember.person_id == user.person_id))
    if member is None:
        return NOT_MEMBER
    if not member.can_approve:
        return NO_APPROVE_RIGHT
    return None


def unit_approval_block(db: Session, user: CurrentUser, building_id: int, unit_id: int) -> str | None:
    """Warning letter / payment plan of a unit: the general rule, plus not for one's own unit."""
    reason = approver_block(db, user, building_id)
    if reason:
        return reason
    if any(p.id == user.person_id for p in common.unit_people(db, unit_id)):
        return OWN_UNIT
    return None


def spending_approval_block(db: Session, user: CurrentUser, building_id: int, ticket: Ticket | None,
                            vendor_id: int | None) -> str | None:
    """A quote or an expense: the general rule, plus the conflicts app.dispatch.approvals checks."""
    from app.dispatch import approvals

    reason = approver_block(db, user, building_id)
    if reason:
        return reason
    conflict = approvals.conflict(db, ticket, user.person_id, vendor_id)
    if conflict == "vendor":
        return VENDOR_IS_YOU
    if conflict == "own_unit":
        return OWN_UNIT_TICKET
    return None


def signatory_block(db: Session, user: CurrentUser, building_id: int) -> str | None:
    member = db.scalar(select(CommitteeMember).where(CommitteeMember.building_id == building_id,
                                                     CommitteeMember.person_id == user.person_id,
                                                     CommitteeMember.is_bank_signatory.is_(True)))
    return None if member is not None else NOT_SIGNATORY


# ---- scheduled jobs and blocked steps (the owner's screen) -------------------------------------
def failed_jobs(db: Session, limit: int = 100) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.status == JobStatus.FAILED, Job.name.notin_(MARKER_JOB_NAMES))
                           .order_by(Job.id.desc()).limit(limit)))


def stuck_jobs(db: Session) -> list[Job]:
    """Jobs that have been `running` for more than an hour (a crash in the middle)."""
    cutoff = utcnow() - STUCK_AFTER
    return list(db.scalars(select(Job).where(Job.status == JobStatus.RUNNING, Job.started_at < cutoff,
                                             Job.name.notin_(MARKER_JOB_NAMES)).order_by(Job.id.desc())))


def jobs_without_handler() -> list[str]:
    registered = scheduler.registered_jobs()
    return [spec.name for spec in scheduler.SCHEDULE if spec.name not in registered]


def last_runs(db: Session) -> list[dict]:
    """For every scheduled job that keeps a run_key: its latest run."""
    out = []
    for spec in scheduler.SCHEDULE:
        if spec.key is None:
            continue
        row = db.scalars(select(Job).where(Job.name == spec.name).order_by(Job.id.desc())).first()
        out.append({"name": spec.name, "job": row})
    return out


_UNIT_RE = re.compile(r"unit (\d+)")
_CASE_RE = re.compile(r"case (\d+)")


def ladder_errors(db: Session, days: int = 30, building_id: int | None = None) -> list[dict]:
    """Debt-ladder steps that could not be done (audit action debt_ladder_error), newest
    first, with the unit and building they belong to. Package 3 records them without a
    building, so the unit id is read from the message."""
    since = utcnow() - timedelta(days=days)
    out = []
    for row in db.scalars(select(AuditLog).where(AuditLog.action == "debt_ladder_error", AuditLog.at >= since)
                          .order_by(AuditLog.id.desc())):
        message = str((row.after_json or {}).get("error", ""))
        match = _UNIT_RE.search(message)
        unit = db.get(Unit, int(match.group(1))) if match else None
        case_match = _CASE_RE.search(message) if unit is None else None      # "case 7: ..." (package 8: resolved too)
        if case_match:
            case = db.get(DebtCase, int(case_match.group(1)))
            unit = db.get(Unit, case.unit_id) if case is not None else None
        if building_id is not None and (unit is None or unit.building_id != building_id):
            continue
        building = db.get(Building, unit.building_id) if unit else None
        out.append({"at": row.at, "message": message, "unit": unit, "building": building,
                    "hint": ladder_hint(message)})
    return out


def ladder_hint(message: str) -> str:
    """A plain-Hebrew guess at what to fix, from the technical message."""
    if "MissingFields" in message or "missing" in message.lower():
        return "חסר נתון שהמכתב צריך (למשל גוש וחלקה, יושב ראש נציגות או בעלים רשומים לדירה). יש להשלים בכרטיס הבניין."
    if "no registered owner" in message:
        return "לדירה אין בעלים רשומים."
    return "יש לבדוק את נתוני הדירה והבניין. הפירוט הטכני מופיע בשורה."


def blocked_reports(db: Session, building_id: int | None = None) -> list[MonthlyReport]:
    stmt = select(MonthlyReport).where(MonthlyReport.status == ReportStatus.BLOCKED).order_by(MonthlyReport.period.desc())
    if building_id is not None:
        stmt = stmt.where(MonthlyReport.building_id == building_id)
    return list(db.scalars(stmt))


def reports_awaiting_review(db: Session) -> list[MonthlyReport]:
    return list(db.scalars(select(MonthlyReport).where(MonthlyReport.status == ReportStatus.DRAFT,
                                                       MonthlyReport.committee_pdf_path.is_not(None))
                           .order_by(MonthlyReport.period)))


def failed_messages(db: Session, limit: int = 50) -> list[Outbox]:
    return list(db.scalars(select(Outbox).where(Outbox.status == OutboxStatus.FAILED).order_by(Outbox.id.desc()).limit(limit)))


def problem_count(db: Session) -> int:
    """The number shown next to "שגיאות ומשימות" in the owner's menu."""
    return (len(failed_jobs(db)) + len(stuck_jobs(db)) + len(ladder_errors(db)) + len(blocked_reports(db))
            + (db.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == OutboxStatus.FAILED)) or 0))


# ---- small lookups the screens share --------------------------------------------------------------
def person_names(db: Session, ids: set[int | None]) -> dict[int, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    return {p.id: p.full_name for p in db.scalars(select(Person).where(Person.id.in_(wanted)))}


def vendor_names(db: Session, ids: set[int | None]) -> dict[int, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    return {v.id: v.name for v in db.scalars(select(Vendor).where(Vendor.id.in_(wanted)))}
