"""Read API of the e-mail intake, in the style of app.billing.service (package 10):
plain dicts, integer agorot next to a ready-to-show string, no commit. For the committee
screens, the 3D building screen and the monthly report. Everything takes building_id and
returns only that building's rows.

    mail_queue(db, building_id)                 what waits for a person, newest first
    utility_history(db, building_id, utility)   confirmed bills, oldest first (a chart)
    utility_summary(db, building_id)            one line per utility: last bill, median, alert
    open_notices(db, building_id)               supplier notices not yet handled
    open_leak_check(db, building_id, ...)       the "next step" for water: a plumber's ticket
"""
from __future__ import annotations

from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing.common import ils
from app.core import audit
from app.core.models import MailAttachment, MailMessage, Ticket, UtilityBill, UtilityNotice
from app.intake import UNIT_HE, UTILITIES, UTILITY_HE, bills


def bill_dict(bill: UtilityBill) -> dict:
    return {
        "bill_id": bill.id, "utility": bill.utility, "utility_he": UTILITY_HE.get(bill.utility, bill.utility),
        "supplier_name": bill.supplier_name, "document_number": bill.document_number,
        "period_start": bill.period_start, "period_end": bill.period_end, "issue_date": bill.issue_date,
        "due_date": bill.due_date, "amount_agorot": bill.amount_agorot,
        "amount_ils": ils(bill.amount_agorot) if bill.amount_agorot is not None else None,
        "amount_net_agorot": bill.amount_net_agorot, "vat_agorot": bill.vat_agorot,
        "consumption_milli": bill.consumption_milli, "consumption": bills._quantity(bill.consumption_milli) if bill.consumption_milli is not None else None,
        "consumption_unit": bill.consumption_unit, "consumption_unit_he": UNIT_HE.get(bill.consumption_unit or ""),
        "meter_number": bill.meter_number, "contract_number": bill.contract_number, "confidence": bill.confidence,
        "method": bill.method, "status": bill.status, "issues": list(bill.issues_json or []),
        "anomaly": bill.anomaly_json, "expense_id": bill.expense_id, "source_file_path": bill.source_file_path,
        "message_id": bill.message_id, "has_file": bool(bill.source_file_path),
    }


def mail_queue(db: Session, building_id: int, *, limit: int = 100) -> dict:
    """{"waiting": [...], "recent": [...]}: each message with its attachments and bills."""
    rows = db.scalars(select(MailMessage).where(MailMessage.building_id == building_id)
                      .order_by(MailMessage.received_at.desc(), MailMessage.id.desc()).limit(limit)).all()
    waiting, recent = [], []
    for message in rows:
        item = {
            "message_id": message.id, "from_address": message.from_address, "from_name": message.from_name,
            "subject": message.subject, "received_at": message.received_at, "status": message.status, "kind": message.kind,
            "reason": message.reason, "auth": message.auth_json or {},
            "attachments": [{"attachment_id": a.id, "filename": a.filename, "size_bytes": a.size_bytes, "stored": a.file_path is not None,
                             "refused_reason": a.refused_reason}
                            for a in db.scalars(select(MailAttachment).where(MailAttachment.message_id == message.id).order_by(MailAttachment.id))],
            "bills": [bill_dict(b) for b in db.scalars(select(UtilityBill).where(UtilityBill.message_id == message.id).order_by(UtilityBill.id))],
        }
        (waiting if message.status in ("quarantined", "needs_review") else recent).append(item)
    return {"waiting": waiting, "recent": recent}


def utility_history(db: Session, building_id: int, utility: str | None = None, *, limit: int = 36) -> list[dict]:
    """Confirmed bills, oldest first. One utility, or all of them."""
    stmt = select(UtilityBill).where(UtilityBill.building_id == building_id, UtilityBill.status == "confirmed")
    if utility:
        stmt = stmt.where(UtilityBill.utility == utility)
    rows = sorted(db.scalars(stmt).all(), key=lambda b: (bills.sort_date(b), b.id))[-limit:]
    return [bill_dict(row) for row in rows]


def utility_summary(db: Session, building_id: int) -> list[dict]:
    """One entry per utility that has at least one confirmed bill: the last bill, how many,
    the median amount, and the comparison of the last bill with the ones before it."""
    out = []
    for utility in UTILITIES:
        rows = utility_history(db, building_id, utility)
        if not rows:
            continue
        last = rows[-1]
        amounts = [r["amount_agorot"] for r in rows if r["amount_agorot"]]
        mid = int(median(amounts)) if amounts else None
        out.append({"utility": utility, "utility_he": UTILITY_HE[utility], "count": len(rows), "last": last,
                    "median_amount_agorot": mid, "median_amount_ils": ils(mid) if mid is not None else None,
                    "comparison": last["anomaly"], "alert": bool(last["anomaly"] and last["anomaly"].get("anomalous"))})
    return out


def open_notices(db: Session, building_id: int) -> list[dict]:
    rows = db.scalars(select(UtilityNotice).where(UtilityNotice.building_id == building_id, UtilityNotice.status == "open")
                      .order_by(UtilityNotice.id.desc())).all()
    return [{"notice_id": n.id, "utility": n.utility, "utility_he": UTILITY_HE.get(n.utility, n.utility), "notice_type": n.notice_type,
             "summary": n.summary, "event_date": n.event_date, "ticket_id": n.ticket_id, "created_at": n.created_at}
            for n in rows]


def open_leak_check(db: Session, building_id: int, *, person_id: int | None, bill_id: int | None = None,
                    notice_id: int | None = None) -> Ticket:
    """The offered next step for water: a plumber's leak check. An ordinary ticket through
    app.dispatch.jobs.open_ticket, so the building's limits and approvals apply unchanged.
    Opened once per bill / notice."""
    from app.dispatch import jobs as dispatch_jobs

    bill = db.get(UtilityBill, bill_id) if bill_id else None
    notice = db.get(UtilityNotice, notice_id) if notice_id else None
    if (bill is not None and bill.building_id != building_id) or (notice is not None and notice.building_id != building_id):
        raise LookupError("the record does not belong to this building")
    if bill is None and notice is None:
        raise LookupError("a bill or a notice is required")
    if notice is not None and notice.ticket_id:
        return db.get(Ticket, notice.ticket_id)
    if bill is not None and (bill.anomaly_json or {}).get("ticket_id"):
        return db.get(Ticket, bill.anomaly_json["ticket_id"])
    reason = "הודעת תאגיד המים על צריכה חריגה" if notice is not None else "חשבון מים גבוה מהרגיל"
    ticket = dispatch_jobs.open_ticket(db, building_id, category="plumbing", location="צנרת המים המשותפת",
                                       description=f"בדיקת נזילה בצנרת המשותפת ({reason}).",
                                       reporter_person_id=person_id, source="utility_alert")
    if notice is not None:
        notice.ticket_id, notice.status = ticket.id, "handled"
    if bill is not None:
        bill.anomaly_json = {**(bill.anomaly_json or {}), "ticket_id": ticket.id}
    db.flush()
    audit.record(db, action="leak_check_opened", entity="tickets", entity_id=ticket.id, building_id=building_id,
                 actor_name=f"person:{person_id}" if person_id else "system", after={"bill_id": bill_id, "notice_id": notice_id})
    return ticket
