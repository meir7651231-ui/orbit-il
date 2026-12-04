"""WhatsApp alerts pushed to the company owner (package 8). Until now these three things
appeared only on screens (docs/wp6-handoff.md open issue 6, docs/wp7-handoff.md note 7):

    a new lead from the landing page          -> new_lead()        (called by routes_leads)
    a scheduled job that failed               -> job_failed()      (scheduler.failure_handlers)
    a debt-ladder step that could not be done -> inside job_failed(), with the apartment and a hint

All go through app.agent.handoff.alert_owner: template `owner_alert`, essential, queued in
the outbox, with a dedupe key so a job that fails every minute alerts once. These are
operational messages to the owner himself, not marketing (plan 2.7). Nothing is sent to
the lead.
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.agent import handoff
from app.core import db as core_db
from app.core import scheduler
from app.core.models import Lead
from app.core.phones import format_phone_local
from app.core.timeutil import local_today
from app.dashboard import alerts

log = logging.getLogger(__name__)

JOB_HE = {
    "create_monthly_charges": "יצירת החיובים החודשיים", "charge_recurring": "חיוב כרטיסי אשראי קבועים",
    "send_payment_requests": "שליחת בקשות התשלום", "retry_failed_charges": "ניסיון חוזר לחיובים שנכשלו",
    "debt_ladder": "הטיפול בחייבים", "collection_status_to_committee": "סטטוס גבייה לנציגות",
    "ticket_sla_watch": "מעקב קריאות פתוחות", "quote_followups": "תזכורות להצעות מחיר",
    "recurring_tasks_open": "פתיחת משימות תקופתיות", "vendor_day_reminders": "תזכורות בוקר לספקים",
    "monthly_close_and_report": "סגירת החודש והדוח", "company_invoices": "חשבוניות החברה",
    "vendor_license_expiry_watch": "מעקב רישיונות וביטוחים", "outbox_dispatch": "שליחת ההודעות",
    "anonymize_closed_buildings": "סגירת בניינים והתממת נתונים", "emergency_escalation_watch": "הסלמת קריאות חירום",
    "purge_expired_leads": "מחיקת לידים ישנים",
}


def new_lead(db: Session, lead: Lead, monthly_fee_text: str) -> int:
    """Tell the owner a committee left its details. Inside the caller's transaction."""
    text = (f"ליד חדש מדף הנחיתה: {lead.contact_name}, {format_phone_local(lead.phone) if lead.phone else 'בלי טלפון'}, "
            f"{lead.address or ''}, {lead.units_count or '?'} דירות. הצעת המחיר שהופקה: {monthly_fee_text} לחודש. "
            "הפונה ביקש שנחזור אליו; הפרטים במסך הלידים")
    return handoff.alert_owner(db, "new_lead", text, detail={"lead_id": lead.id}, dedupe_key=f"new_lead:{lead.id}")


def job_failed(name: str, run_key: str, error: str) -> None:
    """scheduler.failure_handlers entry. Opens its own transaction; never raises."""
    try:
        with core_db.session_scope() as db:
            if name == "debt_ladder" and _ladder_blocked(db):
                return                      # the specific alert (which apartment, what to fix) replaces the general one
            label = JOB_HE.get(name, name)
            handoff.alert_owner(
                db, "job_failed",
                f"המשימה האוטומטית \"{label}\" נכשלה ({run_key}). מה שהצליח נשמר, והשאר לא בוצע. "
                "הפירוט ואפשרות להריץ שוב במסך שגיאות ומשימות",
                detail={"job": name, "run_key": run_key, "error": error[:500]}, dedupe_key=f"job_failed:{run_key}")
    except Exception:  # noqa: BLE001
        log.exception("could not alert the owner about failed job %s", name)


def _ladder_blocked(db: Session) -> int:
    """One alert per blocked apartment per week (the job fails again every day until it is fixed).
    Returns how many blocked steps were found."""
    year, week, _ = local_today().isocalendar()
    found = 0
    for item in alerts.ladder_errors(db, days=1):
        found += 1
        unit, building = item["unit"], item["building"]
        where = f"דירה {unit.number}, {building.address}" if unit is not None and building is not None else "דירה לא מזוהה"
        key = f"ladder_blocked:{unit.id if unit is not None else item['message'][:40]}:{year}-W{week:02d}"
        handoff.alert_owner(db, "debt_step_blocked",
                            f"שלב בטיפול בחייבים נחסם: {where}. {item['hint']} עד שזה יתוקן, הדירה הזאת לא מקבלת "
                            "תזכורות ומכתבים",
                            building_id=building.id if building is not None else None,
                            detail={"unit_id": unit.id if unit is not None else None, "error": item["message"][:300]},
                            dedupe_key=key)
    return found


if job_failed not in scheduler.failure_handlers:
    scheduler.failure_handlers.append(job_failed)
