"""Recurring tasks (plan 4.4, "משימות תקופתיות"): cleaning and gardening by schedule,
periodic elevator checks, fire-equipment checks, insurance renewal, water-tank cleaning.

Every morning (job recurring_tasks_open, 07:00) each task whose next_due has arrived
opens one ticket, unless its previous ticket is still open (work does not pile up). The
ticket goes to the task's vendor: under a service contract it is scheduled for the due
day at once (the next working day when the due day is Shabbat or a holiday and the vendor
does not work then), with no approval and no invoice of its own; otherwise it is triaged like
any ticket, by the building's limits. When the ticket closes, next_due moves to the next
date of the rule after the closing day and last_done_ticket_id is set.

The frequencies themselves are data (recurring_tasks.rrule) that the owner enters; the
plan marks the legally required frequencies as not verified.

Supported rule (a subset of RFC 5545 RRULE, enough for the plan's tasks):
    FREQ=DAILY | WEEKLY | MONTHLY | YEARLY      INTERVAL=n      BYDAY=SU,MO,TU,WE,TH,FR,SA (weekly only)
Weeks start on Sunday. A monthly or yearly rule keeps the day of the month (the 31st
becomes the last day of a shorter month).
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common
from app.core import timeutil
from app.core.models import Building, RecurringTask, Ticket, TicketStatus, Vendor
from app.core.timeutil import ensure_utc, local_to_utc, to_local, utcnow
from app.dispatch import notify, tickets, triage, vendor_quality
from app.dispatch import texts as T

_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}       # Python weekday()
VISIT_HOUR = 8


class RuleError(ValueError):
    pass


def parse_rule(rrule: str) -> dict:
    parts: dict[str, str] = {}
    for chunk in (rrule or "").upper().replace("RRULE:", "").split(";"):
        if "=" in chunk:
            key, value = chunk.split("=", 1)
            parts[key.strip()] = value.strip()
    freq = parts.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise RuleError(f"unsupported rule: {rrule!r}")
    try:
        interval = int(parts.get("INTERVAL", "1"))
    except ValueError as exc:
        raise RuleError(f"bad INTERVAL in {rrule!r}") from exc
    if interval < 1:
        raise RuleError(f"bad INTERVAL in {rrule!r}")
    days: list[int] = []
    if parts.get("BYDAY"):
        if freq != "WEEKLY":
            raise RuleError("BYDAY is supported for weekly rules only")
        for name in parts["BYDAY"].split(","):
            if name.strip() not in _DAYS:
                raise RuleError(f"bad BYDAY in {rrule!r}")
            days.append(_DAYS[name.strip()])
    return {"freq": freq, "interval": interval, "days": sorted(set(days))}


def _week_start(day: date) -> date:
    return day - timedelta(days=(day.weekday() + 1) % 7)             # Sunday


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    year, month = index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def next_occurrence(rrule: str, after: date) -> date:
    """The first date of the rule strictly after `after`, counting from `after` itself."""
    rule = parse_rule(rrule)
    interval = rule["interval"]
    if rule["freq"] == "DAILY":
        return after + timedelta(days=interval)
    if rule["freq"] == "WEEKLY":
        if not rule["days"]:
            return after + timedelta(weeks=interval)
        base = _week_start(after)
        for offset in range(1, 7 * interval + 8):
            day = after + timedelta(days=offset)
            if day.weekday() in rule["days"] and ((_week_start(day) - base).days // 7) % interval == 0:
                return day
        raise RuleError(f"no next date for {rrule!r}")       # pragma: no cover
    if rule["freq"] == "MONTHLY":
        return _add_months(after, interval)
    return _add_months(after, 12 * interval)


def next_due_after(rrule: str, due: date, done_on: date) -> date:
    """The next date of the rule, counted from the due date, that is after the day the work was done."""
    day = due
    for _ in range(5000):
        day = next_occurrence(rrule, day)
        if day > done_on:
            return day
    raise RuleError(f"rule {rrule!r} does not advance")       # pragma: no cover


# ----------------------------------------------------------------------------
# Opening tickets
# ----------------------------------------------------------------------------
def task_id_of(db: Session, ticket: Ticket) -> int | None:
    opened = tickets.last_event(db, ticket.id, "opened")
    value = (opened.data_json or {}).get("recurring_task_id") if opened else None
    return int(value) if value else None


def open_ticket_of(db: Session, task: RecurringTask) -> Ticket | None:
    for ticket in tickets.open_tickets(db, task.building_id):
        if task_id_of(db, ticket) == task.id:
            return ticket
    return None


def open_due(db: Session, now: datetime | None = None) -> list[Ticket]:
    """Open a ticket for every task that is due today or earlier. Returns the new tickets."""
    now = ensure_utc(now or utcnow())
    today = to_local(now).date()
    opened: list[Ticket] = []
    active = {b.id for b in common.billable_buildings(db)}
    for task in db.scalars(select(RecurringTask).where(RecurringTask.next_due.is_not(None), RecurringTask.next_due <= today,
                                                       RecurringTask.paused.is_(False))        # package 9: paused tasks wait
                           .order_by(RecurringTask.id)):
        if task.building_id not in active or open_ticket_of(db, task) is not None:
            continue
        try:
            parse_rule(task.rrule)
        except RuleError as exc:
            notify.to_owner(db, "recurring_rule_error", T.owner_bad_rule(task.title, task.rrule), building_id=task.building_id,
                            detail={"task_id": task.id, "error": str(exc)}, dedupe_key=f"bad_rule:{task.id}:{today.isoformat()}")
            continue
        opened.append(_open(db, task, today))
    return opened


def _open(db: Session, task: RecurringTask, today: date) -> Ticket:
    category = task.trade.value if task.trade else "other"
    ticket = tickets.create(db, task.building_id, category=category, description=task.title, source="recurring",
                            extra={"recurring_task_id": task.id, "due": task.next_due.isoformat()})
    vendor = db.get(Vendor, task.vendor_id) if task.vendor_id else None
    link = triage.contract_link(db, task.building_id, category, today) if vendor is not None else None
    if vendor is not None and link is not None and link.vendor_id == vendor.id and vendor_quality.is_eligible(vendor):
        _schedule_contract_work(db, ticket, task, vendor, _working_day(vendor, max(task.next_due, today)))
    else:
        if vendor is not None and not vendor_quality.is_eligible(vendor):
            vendor_quality.alert_ineligible(db, vendor, task.building_id, task.title, ticket)
        triage.triage(db, ticket)
    return ticket


def _working_day(vendor: Vendor, day: date) -> date:
    """A due day that falls on Shabbat or a holiday moves to the next ordinary day, unless
    the vendor works on those days (the same field that governs emergency calls)."""
    if vendor.available_shabbat_holidays:
        return day
    for _ in range(10):
        if not timeutil.is_rest_day(day):
            return day
        day += timedelta(days=1)
    return day


def _schedule_contract_work(db: Session, ticket: Ticket, task: RecurringTask, vendor: Vendor, day: date) -> None:
    building = db.get(Building, ticket.building_id)
    tickets.transition(db, ticket, TicketStatus.TRIAGED, data={"route": "recurring_contract"})
    ticket.assigned_vendor_id, ticket.approved_agorot = vendor.id, 0
    tickets.transition(db, ticket, TicketStatus.ASSIGNED, data={"vendor_id": vendor.id, "approved_agorot": 0,
                                                                "basis": "contract", "approved_by_person_id": None})
    when_text = T.weekday_date(day)
    notify.to_vendor(db, vendor, notify.T_WORK_ORDER, T.recurring_order(vendor.name, ticket.id, building.address, task.title, when_text),
                     {"vendor_name": vendor.name, "ticket_id": ticket.id, "building_address": f"{building.address}, {building.city}",
                      "work_text": task.title, "contact_text": T.contact_text(triage.contact_person(db, ticket)),
                      "price_text": T.price_terms(0, contract=True)},
                     building_id=building.id, ticket=ticket, about="work_order")
    tickets.add_event(db, ticket, "work_order_sent", {"vendor_id": vendor.id, "approved_agorot": 0, "recurring": True})
    ticket.scheduled_for = local_to_utc(day, time(VISIT_HOUR, 0))
    tickets.transition(db, ticket, TicketStatus.SCHEDULED, data={"vendor_id": vendor.id, "date": day.isoformat(), "time": None,
                                                                 "time_known": False, "when_text": when_text,
                                                                 "source": "recurring"})


def on_ticket_closed(db: Session, ticket: Ticket) -> RecurringTask | None:
    """Called when any ticket closes: move the task's next_due forward."""
    task_id = task_id_of(db, ticket)
    task = db.get(RecurringTask, task_id) if task_id else None
    if task is None:
        return None
    done_on = to_local(ticket.closed_at or utcnow()).date()
    before = task.next_due
    try:
        task.next_due = next_due_after(task.rrule, task.next_due or done_on, done_on)
    except RuleError:
        task.next_due = None
    task.last_done_ticket_id = ticket.id
    tickets.add_event(db, ticket, "recurring_done", {"recurring_task_id": task.id, "was_due": before.isoformat() if before else None,
                                                     "next_due": task.next_due.isoformat() if task.next_due else None})
    return task


# ----------------------------------------------------------------------------
# For the resident agent (events.set_schedule_provider) and the monthly report
# ----------------------------------------------------------------------------
def schedule(db: Session, building_id: int, trade: str | None = None) -> list[dict]:
    """[{"title", "next_due" (date), "vendor_name"}], soonest first. A task whose ticket is
    open shows the day that ticket is scheduled for."""
    stmt = select(RecurringTask).where(RecurringTask.building_id == building_id, RecurringTask.paused.is_(False))
    if trade:
        stmt = stmt.where(RecurringTask.trade == trade)
    items = []
    for task in db.scalars(stmt):
        vendor = db.get(Vendor, task.vendor_id) if task.vendor_id else None
        due = task.next_due
        current = open_ticket_of(db, task)
        if current is not None and current.scheduled_for is not None:
            due = to_local(current.scheduled_for).date()
        items.append({"title": task.title, "next_due": due, "vendor_name": vendor.name if vendor else None,
                      "task_id": task.id, "open_ticket_id": current.id if current else None})
    items.sort(key=lambda i: (i["next_due"] is None, i["next_due"] or date.max, i["task_id"]))
    return items


def overview(db: Session, building_id: int, period: str | None = None, days_ahead: int = 30) -> dict:
    """For the monthly report (plan 4.7): tasks done in the period (YYYY-MM) and tasks coming up."""
    today = to_local(utcnow()).date()
    done, upcoming = [], []
    for task in db.scalars(select(RecurringTask).where(RecurringTask.building_id == building_id).order_by(RecurringTask.id)):
        last = db.get(Ticket, task.last_done_ticket_id) if task.last_done_ticket_id else None
        if last is not None and last.closed_at is not None and (period is None or to_local(last.closed_at).strftime("%Y-%m") == period):
            done.append({"task_id": task.id, "title": task.title, "ticket_id": last.id, "done_on": to_local(last.closed_at).date()})
        if not task.paused and task.next_due is not None and task.next_due <= today + timedelta(days=days_ahead):
            upcoming.append({"task_id": task.id, "title": task.title, "next_due": task.next_due, "overdue": task.next_due < today})
    return {"done": done, "upcoming": upcoming}
