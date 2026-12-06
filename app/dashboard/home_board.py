"""The home screen of a building: the rows of the "today in the building" board and the keys of
the key cabinet.

Nothing here is invented. A row is a record the database holds (an open ticket, a request that
waits for the committee, a payment that came in today, a periodic task that is due) and a key is
an area of the committee screens with a status computed from the same figures the area's own page
shows. The board has fixed widths, so texts are cut on a word boundary; the full sentence travels
with the row for screen readers and for the key card.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent.texts import CATEGORY_HE
from app.billing.common import ils
from app.core.models import (
    Agreement,
    AssemblyResolution,
    Building,
    BuildingVendor,
    Document,
    MonthlyReport,
    Payment,
    Ticket,
    TicketStatus,
    Unit,
)
from app.core.timeutil import format_period, local_to_utc, to_local, utcnow
from app.dispatch import recurring

TIME_W, TEXT_W, STATE_W = 5, 17, 8           # flap cells per column
TEXT_W_PHONE = 15                            # a phone shows this many cells of the text
MAX_ROWS, MIN_ROWS = 8, 6
RED, YELLOW, GREEN, PLAIN = "r", "y", "g", ""
_RANK = {RED: 0, YELLOW: 1, PLAIN: 2, GREEN: 3}
ALERT, WARN = "alert", "warn"
EXPIRY_DAYS = 30                             # the vendors screen warns this long before a licence ends
UPCOMING_DAYS = 7

# ticket status -> (word on the board, lamp colour)
_TICKET_STATE = {
    TicketStatus.NEW.value: ("חדשה", YELLOW), TicketStatus.TRIAGED.value: ("נבדקה", PLAIN),
    TicketStatus.AWAITING_QUOTES.value: ("הצעות", PLAIN), TicketStatus.AWAITING_APPROVAL.value: ("לאישור", RED),
    TicketStatus.ASSIGNED.value: ("הועברה", PLAIN), TicketStatus.SCHEDULED.value: ("מתוזמן", PLAIN),
    TicketStatus.IN_PROGRESS.value: ("בטיפול", YELLOW), TicketStatus.DONE_BY_VENDOR.value: ("לאימות", YELLOW),
    TicketStatus.ESCALATED.value: ("אצל מנהל", YELLOW),
}


def fit(text: str, width: int) -> str:
    """The text cut to the board's width, on a word boundary when one is close enough."""
    text = " ".join(str(text or "").split())
    if len(text) <= width:
        return text
    cut = text[:width + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space >= width // 2 else text[:width]).rstrip(" ,.:;־-")


def _clock(moment: datetime) -> str:
    return f"{moment:%H:%M}"


def _day(value: date) -> str:
    return f"{value.day:02d}.{value.month:02d}"


def _when(moment: datetime | None, today: date) -> str:
    """HH:MM for something that happens today, DD.MM for another day."""
    if moment is None:
        return ""
    local = to_local(moment)
    return _clock(local) if local.date() == today else _day(local.date())


def _row(when: str, text: str, state: str, colour: str, key: str, href: str, label: str, order: datetime | date | None = None) -> dict:
    return {"time": when, "text": fit(text, TEXT_W), "short": fit(text, TEXT_W_PHONE), "state": fit(state, STATE_W), "colour": colour, "key": key,
            "href": href, "label": label, "_order": order}


def _key(key_id: str, name: str, href: str, state: str, level: str = "", lines: list[str] | None = None) -> dict:
    return {"id": key_id, "name": name, "href": href, "state": state, "level": level, "lines": lines or []}


def payments_today(db: Session, building_id: int, today: date) -> list[dict]:
    """Payments recorded since local midnight (reversals excluded), oldest first."""
    since = local_to_utc(today, time(0, 0))
    rows = db.execute(select(Payment, Unit.number).join(Unit, Unit.id == Payment.unit_id, isouter=True)
                      .where(Payment.building_id == building_id, Payment.received_at >= since,
                             Payment.received_at < since + timedelta(days=1), Payment.amount_agorot > 0)
                      .order_by(Payment.received_at, Payment.id))
    return [{"at": payment.received_at, "amount_agorot": payment.amount_agorot, "unit_number": number}
            for payment, number in rows]


def closed_today(db: Session, building_id: int, today: date) -> list[Ticket]:
    since = local_to_utc(today, time(0, 0))
    return list(db.scalars(select(Ticket).where(
        Ticket.building_id == building_id, Ticket.closed_at >= since, Ticket.closed_at < since + timedelta(days=1),
        Ticket.status.in_([TicketStatus.CLOSED, TicketStatus.VERIFIED])).order_by(Ticket.closed_at, Ticket.id)))


def vendor_figures(db: Session, building_id: int, today: date) -> dict:
    """How many vendors work with the building, and how many of them have a licence or an
    insurance that has ended or ends within EXPIRY_DAYS (what the vendors screen marks)."""
    soon = today + timedelta(days=EXPIRY_DAYS)
    seen: dict[int, bool] = {}
    for link in db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id)):
        vendor = link.vendor
        if vendor is None:
            continue
        expiring = any(day is not None and day <= soon for day in (vendor.license_expiry, vendor.insurance_expiry))
        seen[vendor.id] = seen.get(vendor.id, False) or expiring
    return {"count": len(seen), "expiring": sum(1 for flag in seen.values() if flag)}


def build(db: Session, building: Building, base: str, *, reconciliation, collection, tickets: dict, waiting: dict,
          statement: dict, blocked_reports: list, ladder_errors: list, unmatched: int, committee: list,
          now: datetime | None = None) -> dict:
    """{"rows", "hidden_rows", "blank_rows", "keys", "waiting_keys", "clock", "timezone"} for the home screen."""
    local = to_local(now or utcnow())
    today = local.date()
    rows: list[dict] = []

    # ---- what waits for the committee --------------------------------------------------------
    for report in blocked_reports:
        period = format_period(report.period)
        rows.append(_row("", f"דוח {period}", "חסום", RED, "reports", f"{base}/reports",
                         f"סגירת {period} חסומה: יש פער בין הפנקס לבנק"))
    for letter in waiting["letters"]:
        number = letter["unit"].number
        rows.append(_row(_when(letter["action"].at, today), f"מכתב לדירה {number}", "לחתימה", RED, "debt",
                         f"{base}/debtors", f"מכתב התראה לפני תביעה לדירה {number} מחכה לאישור", letter["action"].at))
    waiting_ticket_ids = set()
    for item in waiting["tickets"]:
        waiting_ticket_ids.add(item["ticket_id"])
        rows.append(_row(_when(item.get("requested_at"), today), f"הצעה לקריאה {item['ticket_id']}", "לאישור", RED,
                         "calls", f"{base}/tickets/{item['ticket_id']}",
                         f"הצעת מחיר לקריאה {item['ticket_id']} מחכה לאישור: {item['summary']}", item.get("requested_at")))
    for expense in waiting["expenses"]:
        rows.append(_row(_day(expense.invoice_date) if expense.invoice_date else "", f"הוצאה {expense.category}", "לאישור",
                         RED, "expenses", f"{base}/expenses",
                         f"הוצאה {expense.id}, {expense.category}, {ils(expense.amount_agorot)} ₪, מחכה לאישור", expense.invoice_date))
    for batch in waiting["batches"]:
        rows.append(_row("", f"רשימת תשלומים {batch.id}", "לביצוע", RED, "batches", f"{base}/payment-batches",
                         f"רשימת תשלומים {batch.id}, {ils(batch.total_agorot)} ₪, מחכה לביצוע בבנק"))

    # ---- open service calls --------------------------------------------------------------------
    for ticket in tickets["tickets"]:
        if ticket["ticket_id"] in waiting_ticket_ids:
            continue
        state, colour = _TICKET_STATE.get(ticket["status"], (ticket["status"], PLAIN))
        if ticket["overdue"]:
            state, colour = "חורגת", RED
        elif ticket["urgency"] == "emergency":
            colour = RED
        scheduled = ticket.get("scheduled_for")
        category = CATEGORY_HE.get(ticket["category"], ticket["category"])
        visit = f", ביקור {_when(scheduled, today)}" if scheduled else ""
        rows.append(_row(_when(scheduled or ticket["opened_at"], today), f"{ticket['ticket_id']} {category}", state, colour,
                         "calls", f"{base}/tickets/{ticket['ticket_id']}",
                         f"קריאה {ticket['ticket_id']}, {category}: {ticket['summary']}{visit}", scheduled or ticket["opened_at"]))

    # ---- the bank ------------------------------------------------------------------------------
    if statement.get("reminder"):
        rows.append(_row("", "דף בנק", "להעלות", YELLOW, "bank", f"{base}/bank",
                         "עוד לא הועלה דף בנק" if statement.get("last_upload_at") is None
                         else f"עברו {statement['days_since']} ימים מאז שהועלה דף בנק"))
    if unmatched:
        rows.append(_row("", "תנועה לא מזוהה" if unmatched == 1 else f"{unmatched} תנועות בבנק", "לזיהוי", YELLOW, "bank",
                         f"{base}/bank", "תנועה אחת בדף הבנק לא זוהתה" if unmatched == 1
                         else f"{unmatched} תנועות בדף הבנק לא זוהו"))

    # ---- periodic tasks that are due soon ------------------------------------------------------
    upcoming = [t for t in recurring.schedule(db, building.id)
                if t["next_due"] is not None and t["next_due"] <= today + timedelta(days=UPCOMING_DAYS)
                and t["open_ticket_id"] is None]                 # a task with an open ticket is already a ticket row
    for task in upcoming:
        late = task["next_due"] < today
        rows.append(_row(_day(task["next_due"]), task["title"], "באיחור" if late else "מתוכנן", YELLOW if late else PLAIN,
                         "setup", f"{base}/setup/tasks",
                         f"משימה תקופתית: {task['title']}, {'הייתה אמורה להתבצע' if late else 'מתוכננת'} ב־{_day(task['next_due'])}",
                         task["next_due"]))

    # ---- what already happened today -----------------------------------------------------------
    paid = payments_today(db, building.id, today)
    for payment in paid:
        who = f"דירה {payment['unit_number']}" if payment["unit_number"] else "תשלום"
        rows.append(_row(_clock(to_local(payment["at"])), f"{who} שילמה" if payment["unit_number"] else who, "התקבל", GREEN,
                         "billing", f"{base}/billing", f"{who}: התקבל תשלום של {ils(payment['amount_agorot'])} ₪", payment["at"]))
    closed = closed_today(db, building.id, today)
    for ticket in closed:
        category = CATEGORY_HE.get(ticket.category, ticket.category)
        rows.append(_row(_clock(to_local(ticket.closed_at)), f"{ticket.id} {category}", "נסגרה", GREEN, "calls",
                         f"{base}/tickets/{ticket.id}", f"קריאה {ticket.id}, {category}, נסגרה היום", ticket.closed_at))

    def moment(value) -> datetime:
        """Rows of one colour go oldest first; a row without a moment of its own leads its colour."""
        if isinstance(value, datetime):
            return to_local(value).replace(tzinfo=None)
        return datetime.combine(value, time(0, 0)) if isinstance(value, date) else datetime.min

    rows.sort(key=lambda r: (_RANK[r["colour"]], moment(r["_order"])))
    for row in rows:
        del row["_order"]
    shown = rows[:MAX_ROWS]

    # ---- the keys ------------------------------------------------------------------------------
    units_charged = collection.units_paid + collection.units_partial + collection.units_open
    vendors = vendor_figures(db, building.id, today)
    documents = sum(db.scalar(select(func.count()).select_from(model).where(model.building_id == building.id)) or 0
                    for model in (Document, Agreement, AssemblyResolution))       # the three lists of the documents screen
    last_report = db.scalar(select(MonthlyReport).where(MonthlyReport.building_id == building.id)
                            .order_by(MonthlyReport.period.desc()).limit(1))
    approvers = sum(1 for member in committee if member.can_approve)
    period = format_period(collection.period)

    keys = [
        _key("units", "דירות", f"{base}/units",
             f"{collection.units_paid} מ־{units_charged} שילמו" if units_charged else f"{building.units_count} דירות",
             WARN if collection.units_in_debt else "",
             [f"{building.units_count} דירות בבניין",
              f"{collection.units_paid} שילמו את {period} במלואו, {collection.units_partial} חלקית, {collection.units_open} עוד לא"]),
        _key("billing", "חיובים", f"{base}/billing", collection.rate_text if collection.charged_agorot else "אין חיובים",
             "", ["לא התקבלו תשלומים היום" if not paid
                  else f"התקבל היום תשלום אחד, {ils(paid[0]['amount_agorot'])} ₪" if len(paid) == 1
                  else f"התקבלו היום {len(paid)} תשלומים, {ils(sum(p['amount_agorot'] for p in paid))} ₪"]),
        _key("debt", "חייבים", f"{base}/debtors",
             "מכתב לחתימה" if waiting["letters"] else "שלב נחסם" if ladder_errors
             else f"{collection.units_in_debt} בפיגור" if collection.units_in_debt else "אין חובות",
             ALERT if waiting["letters"] or ladder_errors else WARN if collection.units_in_debt else ""),
        _key("calls", "קריאות", f"{base}/tickets",
             f"{len(waiting['tickets'])} לאישור" if waiting["tickets"] else f"{tickets['overdue']} חורגות" if tickets["overdue"]
             else f"{tickets['open']} פתוחות" if tickets["open"] else "אין פתוחות",
             ALERT if waiting["tickets"] or tickets["overdue"] else WARN if tickets["open"] else "",
             [f"{len(closed)} קריאות נסגרו היום" if len(closed) != 1 else "קריאה אחת נסגרה היום"] if closed else []),
        _key("expenses", "הוצאות", f"{base}/expenses",
             f"{len(waiting['expenses'])} לאישור" if waiting["expenses"] else "אין ממתינות", ALERT if waiting["expenses"] else ""),
        _key("batches", "תשלומים", f"{base}/payment-batches",
             "רשימה לביצוע" if waiting["batches"] else "אין רשימה פתוחה", ALERT if waiting["batches"] else ""),
        _key("bank", "בנק", f"{base}/bank", f"{ils(reconciliation.bank_balance_agorot)} ₪",
             WARN if unmatched or statement.get("reminder") else ""),
        _key("vendors", "ספקים", f"{base}/vendors",
             f"{vendors['expiring']} לחידוש" if vendors["expiring"] else f"{vendors['count']} ספקים" if vendors["count"] else "אין ספקים",
             WARN if vendors["expiring"] else "",
             [f"{vendors['count']} ספקים עובדים עם הבניין" if vendors["count"] != 1 else "ספק אחד עובד עם הבניין"]
             + ([f"ל־{vendors['expiring']} מהם רישיון או ביטוח שפג או יפוג בתוך {EXPIRY_DAYS} יום"] if vendors["expiring"] else [])),
        _key("documents", "מסמכים", f"{base}/documents", "אין מסמכים" if not documents else f"{documents} מסמכים" if documents != 1 else "מסמך אחד", "",
             ["הסכם הניהול, פרוטוקולים של אסיפות ומסמכים שהועלו"]),
        _key("reports", "דוחות", f"{base}/reports",
             "סגירה חסומה" if blocked_reports else f"{format_period(last_report.period)}" if last_report else "אין דוח עדיין",
             ALERT if blocked_reports else "",
             [f"הדוח האחרון: {format_period(last_report.period)}" if last_report else "עוד לא הופק דוח חודשי"]),
        _key("export", "ייצוא", f"{base}/export", "כל הנתונים", "", ["הורדה של כל נתוני הבניין בקובץ אחד"]),
        _key("setup", "ניהול", f"{base}/setup",
             "אין מורשה לאשר" if not approvers else f"{len(committee)} בנציגות" if len(committee) != 1 else "חבר נציגות אחד",
             ALERT if not approvers else WARN if any(t["next_due"] < today for t in upcoming) else "",
             [f"משימה תקופתית: {t['title']}, {_day(t['next_due'])}" for t in upcoming]),
    ]
    for number, key in enumerate(keys, start=1):
        key["number"] = f"{number:02d}"
    return {"rows": shown, "hidden_rows": len(rows) - len(shown), "blank_rows": max(0, MIN_ROWS - len(shown)),
            "all_rows": rows, "keys": keys, "waiting_keys": sum(1 for key in keys if key["level"] == ALERT),
            "clock": _clock(local), "timezone": str(local.tzinfo), "widths": {"time": TIME_W, "text": TEXT_W, "state": STATE_W}}
