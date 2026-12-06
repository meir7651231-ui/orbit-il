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
    Expense,
    ExpenseStatus,
    MonthlyReport,
    Payment,
    RecurringTask,
    Ticket,
    TicketEvent,
    TicketStatus,
    Unit,
    Vendor,
)
from app.core.timeutil import ensure_utc, format_period, local_to_utc, to_local, utcnow

TIME_W, TEXT_W, STATE_W = 5, 17, 8           # flap cells per column
TEXT_W_PHONE = 15                            # a phone shows this many cells of the text
MAX_ROWS, MIN_ROWS = 8, 6
RED, YELLOW, GREEN, PLAIN = "r", "y", "g", ""
_RANK = {RED: 0, YELLOW: 1, PLAIN: 2, GREEN: 3}
ALERT, WARN = "alert", "warn"
REFRESH_HEADER = "x-nd-refresh"             # sent by home.js with its once-a-minute re-read of the page
EXPIRY_DAYS = 30                             # the vendors screen warns this long before a licence ends
UPCOMING_DAYS = 7

# ticket status -> (word on the board, lamp colour)
_TICKET_STATE = {
    TicketStatus.NEW.value: ("חדשה", YELLOW), TicketStatus.TRIAGED.value: ("נבדקה", PLAIN),
    TicketStatus.AWAITING_QUOTES.value: ("הצעות", PLAIN), TicketStatus.AWAITING_APPROVAL.value: ("לאישור", RED),
    TicketStatus.ASSIGNED.value: ("הועברה", PLAIN), TicketStatus.SCHEDULED.value: ("מתוזמן", PLAIN),
    TicketStatus.IN_PROGRESS.value: ("בטיפול", YELLOW), TicketStatus.DONE_BY_VENDOR.value: ("לאימות", YELLOW),
    TicketStatus.ESCALATED.value: ("אצל מנהל", YELLOW),
    TicketStatus.VERIFIED.value: ("אומתה", PLAIN),            # the work was confirmed; the ticket waits for its invoice
}
FIRST, NORMAL = 0, 1                         # within one colour: an emergency leads, whatever its hour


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


def _row(when: str, text: str, state: str, colour: str, key: str, href: str, label: str, order: datetime | date | None = None,
         priority: int = NORMAL) -> dict:
    return {"time": when, "text": fit(text, TEXT_W), "short": fit(text, TEXT_W_PHONE), "state": fit(state, STATE_W), "colour": colour, "key": key,
            "href": href, "label": label, "_order": order, "_priority": priority}


def _key(key_id: str, name: str, href: str, state: str, level: str = "", lines: list[str] | None = None) -> dict:
    return {"id": key_id, "name": name, "href": href, "state": state, "level": level, "lines": lines or []}


def _local_day(today: date) -> tuple[datetime, datetime]:
    """The UTC moments at which the local day starts and ends (a day is 23 or 25 hours long when the clock changes)."""
    return local_to_utc(today, time(0, 0)), local_to_utc(today + timedelta(days=1), time(0, 0))


def payments_today(db: Session, building_id: int, today: date) -> list[dict]:
    """Payments recorded for the local day, oldest first. A reversal is not a payment, and a
    payment that was reversed is no longer one (billing shows it struck out)."""
    since, until = _local_day(today)
    rows = db.execute(select(Payment, Unit.number).join(Unit, Unit.id == Payment.unit_id, isouter=True)
                      .where(Payment.building_id == building_id, Payment.received_at >= since,
                             Payment.received_at < until, Payment.amount_agorot > 0)
                      .order_by(Payment.received_at, Payment.id)).all()
    marks = [f"reversal:{payment.id}" for payment, _ in rows]
    reversed_ids = set(db.scalars(select(Payment.provider_payment_id).where(Payment.provider_payment_id.in_(marks)))) if marks else set()
    return [{"at": payment.received_at, "amount_agorot": payment.amount_agorot, "unit_number": number}
            for payment, number in rows if f"reversal:{payment.id}" not in reversed_ids]


def closed_today(db: Session, building_id: int, today: date) -> list[Ticket]:
    """Tickets closed during the local day. A duplicate report that was merged into another
    ticket is not a ticket of its own (the tickets screen leaves it out too)."""
    since, until = _local_day(today)
    return list(db.scalars(select(Ticket).where(
        Ticket.building_id == building_id, Ticket.closed_at >= since, Ticket.closed_at < until,
        Ticket.parent_ticket_id.is_(None),
        Ticket.status.in_([TicketStatus.CLOSED, TicketStatus.VERIFIED])).order_by(Ticket.closed_at, Ticket.id)))


def vendor_figures(db: Session, building_id: int, today: date) -> dict:
    """How many vendors work with the building, how many of them have a licence or an insurance
    that has ended or ends within EXPIRY_DAYS, and how many have no insurance date at all
    (the three things the vendors screen marks). One query, whatever the number of vendors."""
    soon = today + timedelta(days=EXPIRY_DAYS)
    vendors = list(db.scalars(select(Vendor).where(Vendor.id.in_(
        select(BuildingVendor.vendor_id).where(BuildingVendor.building_id == building_id)))))
    expiring = sum(1 for v in vendors if any(day is not None and day <= soon for day in (v.license_expiry, v.insurance_expiry)))
    return {"count": len(vendors), "expiring": expiring, "uninsured": sum(1 for v in vendors if v.insurance_expiry is None)}


def upcoming_tasks(db: Session, building_id: int, today: date, open_ticket_ids: list[int]) -> list[dict]:
    """Periodic tasks that are due within UPCOMING_DAYS (or late) and have no open ticket: a task
    whose ticket is open is already a ticket row. The same rule as app.dispatch.recurring.schedule,
    read with two queries instead of one per task and open ticket."""
    tasks = list(db.scalars(select(RecurringTask).where(
        RecurringTask.building_id == building_id, RecurringTask.paused.is_(False), RecurringTask.next_due.is_not(None),
        RecurringTask.next_due <= today + timedelta(days=UPCOMING_DAYS)).order_by(RecurringTask.next_due, RecurringTask.id)))
    if not tasks:
        return []
    busy: set[int] = set()
    if open_ticket_ids:
        latest: dict[int, TicketEvent] = {}
        for event in db.scalars(select(TicketEvent).where(TicketEvent.ticket_id.in_(open_ticket_ids), TicketEvent.type == "opened")
                                .order_by(TicketEvent.id)):
            latest[event.ticket_id] = event
        for event in latest.values():
            value = (event.data_json or {}).get("recurring_task_id")
            if value:
                busy.add(int(value))
    return [{"title": task.title, "next_due": task.next_due, "task_id": task.id} for task in tasks if task.id not in busy]


def approved_unlisted(db: Session, building_id: int) -> list[Expense]:
    """Approved expenses that are in no payment list yet: what the payment-lists screen offers to put in a list."""
    return list(db.scalars(select(Expense).where(Expense.building_id == building_id, Expense.status == ExpenseStatus.APPROVED)
                           .order_by(Expense.id)))


def build(db: Session, building: Building, base: str, *, reconciliation, collection, tickets: dict, waiting: dict,
          statement: dict, blocked_reports: list, ladder_errors: list, unmatched: int, committee: list,
          now: datetime | None = None) -> dict:
    """{"rows", "hidden_rows", "blank_rows", "keys", "waiting_keys", "clock", "timezone"} for the home screen."""
    now = ensure_utc(now or utcnow())
    local = to_local(now)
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
    emergencies = sum(1 for t in tickets["tickets"] if t["urgency"] == "emergency")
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
    unlisted = approved_unlisted(db, building.id)
    if unlisted:
        many = len(unlisted) != 1
        rows.append(_row("", f"{len(unlisted)} הוצאות מאושרות" if many else "הוצאה מאושרת", "לרשימה", YELLOW, "batches",
                         f"{base}/payment-batches",
                         (f"{len(unlisted)} הוצאות מאושרות" if many else "הוצאה מאושרת אחת")
                         + f", {ils(sum(e.amount_agorot for e in unlisted))} ₪, עוד לא נכנסו לרשימת תשלומים"))

    # ---- open service calls --------------------------------------------------------------------
    for ticket in tickets["tickets"]:
        if ticket["ticket_id"] in waiting_ticket_ids:
            continue
        state, colour = _TICKET_STATE.get(ticket["status"], ("פתוחה", PLAIN))
        emergency = ticket["urgency"] == "emergency"
        if ticket["overdue"]:
            state, colour = "חורגת", RED
        elif emergency:
            state, colour = "חירום", RED
        scheduled = ticket.get("scheduled_for")
        category = CATEGORY_HE.get(ticket["category"], ticket["category"])
        visit = f", ביקור {_when(scheduled, today)}" if scheduled else ""
        rows.append(_row(_when(scheduled or ticket["opened_at"], today), f"{ticket['ticket_id']} {category}", state, colour,
                         "calls", f"{base}/tickets/{ticket['ticket_id']}",
                         f"קריאה {ticket['ticket_id']}, {category}: {ticket['summary']}{visit}", scheduled or ticket["opened_at"],
                         FIRST if emergency else NORMAL))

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
    upcoming = upcoming_tasks(db, building.id, today, [t["ticket_id"] for t in tickets["tickets"]])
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
        # a transfer found in a bank statement is dated noon of its day: no hour is shown before that hour comes
        clock = _clock(to_local(payment["at"])) if ensure_utc(payment["at"]) <= now else ""
        rows.append(_row(clock, f"{who} שילמה" if payment["unit_number"] else who, "התקבל", GREEN,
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

    rows.sort(key=lambda r: (_RANK[r["colour"]], r["_priority"], moment(r["_order"])))
    for row in rows:
        del row["_order"], row["_priority"]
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
             else "קריאת חירום" if emergencies else f"{tickets['open']} פתוחות" if tickets["open"] else "אין פתוחות",
             ALERT if waiting["tickets"] or tickets["overdue"] or emergencies else WARN if tickets["open"] else "",
             [f"{len(closed)} קריאות נסגרו היום" if len(closed) != 1 else "קריאה אחת נסגרה היום"] if closed else []),
        _key("expenses", "הוצאות", f"{base}/expenses",
             f"{len(waiting['expenses'])} לאישור" if waiting["expenses"] else "אין ממתינות", ALERT if waiting["expenses"] else ""),
        _key("batches", "תשלומים", f"{base}/payment-batches",
             "רשימה לביצוע" if waiting["batches"] else f"{len(unlisted)} לרשימה" if unlisted else "אין רשימה פתוחה",
             ALERT if waiting["batches"] else WARN if unlisted else "",
             [(f"{len(unlisted)} הוצאות מאושרות" if len(unlisted) != 1 else "הוצאה מאושרת אחת")
              + f", {ils(sum(e.amount_agorot for e in unlisted))} ₪, עוד לא נכנסו לרשימת תשלומים"] if unlisted else []),
        _key("bank", "בנק", f"{base}/bank", f"{ils(reconciliation.bank_balance_agorot)} ₪",
             WARN if unmatched or statement.get("reminder") else ""),
        _key("vendors", "ספקים", f"{base}/vendors",
             f"{vendors['expiring']} לחידוש" if vendors["expiring"] else f"{vendors['uninsured']} בלי ביטוח" if vendors["uninsured"]
             else f"{vendors['count']} ספקים" if vendors["count"] else "אין ספקים",
             WARN if vendors["expiring"] or vendors["uninsured"] else "",
             [f"{vendors['count']} ספקים עובדים עם הבניין" if vendors["count"] != 1 else "ספק אחד עובד עם הבניין"]
             + ([f"ל־{vendors['expiring']} מהם רישיון או ביטוח שפג או יפוג בתוך {EXPIRY_DAYS} יום"] if vendors["expiring"] else [])
             + ([f"ל־{vendors['uninsured']} מהם לא הוזן תוקף ביטוח"] if vendors["uninsured"] else [])),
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
