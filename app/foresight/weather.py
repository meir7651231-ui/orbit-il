"""Official weather warnings -> a building's preparation checklist, once per warning (package 10).

    poll()       reads the provider (app.adapters: MockWeather / ImsWeather), stores every
                 warning once (weather_warnings.external_id), and for every active building
                 whose area a relevant warning covers calls run_for_building()
    run          one row in weather_runs per (building, hazard, day of the event): the unique
                 constraint is what makes "once per warning" true under re-runs, restarts and
                 the service re-publishing the same event as an "update"

What a run does: tells the committee and the owner, in plain Hebrew, what is expected and what
the system is doing; opens the preventive tasks the building OPTED INTO, each as an ordinary
ticket (app.dispatch): under a service contract it goes to the contract vendor, within the
instant limit to the default vendor, and anything else waits for a quote and the committee's
approval, exactly like a ticket a resident opened. No task is on by default. Residents are
messaged only when the committee switched that on. Nothing is sent as an emergency.

Relevant = a hazard the checklist knows (flood, storm, wind, snow, heat, cold) at or above the
building's level (default: orange), not yet over. Sea, fog and visibility warnings are stored
and ignored.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.base import WeatherWarningItem
from app.billing import common
from app.core import audit, scheduler
from app.core.models import Building, Ticket, WeatherRun, WeatherSetting, WeatherWarning
from app.core.timeutil import ensure_utc, to_local, utcnow
from app.dispatch import tickets
from app.foresight import HAZARD_HE, LEVEL_HE, LEVEL_ORDER, areas, notify

log = logging.getLogger(__name__)
DEFAULT_MIN_LEVEL = "orange"
TRADES = ("plumbing", "electric", "cleaning", "gardening", "other")

# key -> (title, where, hazards, default trade). The committee turns each on and chooses the trade.
TASKS: dict[str, tuple[str, str, tuple[str, ...], str]] = {
    "gutters": ("ניקוי ובדיקת מרזבים וקולטני מי גשם בגג", "גג הבניין", ("flood", "storm", "snow"), "plumbing"),
    "pumps": ("בדיקת בור הניקוז, משאבת הניקוז והמשאבה הראשית", "חדר המשאבות", ("flood", "storm"), "plumbing"),
    "parking_drains": ("בדיקת פתחי הניקוז בחניון ובכניסה לבניין", "חניון וכניסה", ("flood",), "plumbing"),
    "roof_items": ("קיבוע או פינוי חפצים רופפים בגג ובשטחים המשותפים", "גג ושטחים משותפים", ("wind", "storm"), "other"),
    "exposed_pipes": ("בדיקת צנרת חשופה לפני קרה", "צנרת חיצונית", ("cold",), "plumbing"),
    "heat_systems": ("בדיקת חדר המשאבות ולוח החשמל המשותף לפני עומס חום", "לוח החשמל המשותף", ("heat",), "electric"),
}
RESIDENT_ADVICE = {
    "flood": "מומלץ לוודא שחלונות חדר המדרגות סגורים ושאין חפצים שחוסמים פתחי ניקוז.",
    "storm": "מומלץ לסגור חלונות בחדר המדרגות ולהכניס חפצים קלים מהמרפסות.",
    "wind": "מומלץ להכניס או לקשור חפצים במרפסות ולסגור חלונות.",
    "snow": "מומלץ להיערך להפרעות בתנועה ולהיזהר מהחלקה בכניסה לבניין.",
    "heat": "מומלץ להקפיד על שתייה ולהימנע ממאמץ בשעות החמות.",
    "cold": "מומלץ להיזהר מהחלקה בכניסה ובחניון בשעות הבוקר.",
}


# ---- settings ----------------------------------------------------------------------------
def settings_of(db: Session, building_id: int, *, create: bool = False) -> WeatherSetting | None:
    row = db.scalar(select(WeatherSetting).where(WeatherSetting.building_id == building_id))
    if row is None and create:
        row = WeatherSetting(building_id=building_id, enabled=True, min_level=DEFAULT_MIN_LEVEL, notify_residents=False,
                             tasks_json={})
        db.add(row)
        db.flush()
    return row


def view(db: Session, building: Building) -> dict:
    """The effective settings of a building (defaults when nothing was saved)."""
    row = settings_of(db, building.id)
    own = areas.clean_keys(row.areas_json) if row and row.areas_json else []
    from_city = list(areas.areas_for_city(building.city))
    chosen = (row.tasks_json or {}) if row else {}
    tasks = []
    for key, (title, where, hazards, trade) in TASKS.items():
        saved = chosen.get(key) or {}
        tasks.append({"key": key, "title": title, "where": where, "hazards": hazards,
                      "hazards_he": ", ".join(HAZARD_HE[h] for h in hazards), "enabled": bool(saved.get("enabled")),
                      "trade": saved.get("trade") if saved.get("trade") in TRADES else trade})
    return {"enabled": row.enabled if row else True, "min_level": row.min_level if row else DEFAULT_MIN_LEVEL,
            "notify_residents": bool(row.notify_residents) if row else False, "areas": own or from_city,
            "areas_source": "owner" if own else ("city" if from_city else "none"), "areas_he": areas.names(own or from_city),
            "tasks": tasks}


def save(db: Session, building_id: int, *, enabled: bool, min_level: str, notify_residents: bool, task_choices: dict,
         area_keys: list[str] | None, person_id: int | None) -> WeatherSetting:
    row = settings_of(db, building_id, create=True)
    before = {"enabled": row.enabled, "min_level": row.min_level, "notify_residents": row.notify_residents,
              "tasks": row.tasks_json, "areas": row.areas_json}
    row.enabled = bool(enabled)
    row.min_level = min_level if min_level in LEVEL_ORDER else DEFAULT_MIN_LEVEL
    row.notify_residents = bool(notify_residents)
    row.tasks_json = {key: {"enabled": bool(choice.get("enabled")),
                            "trade": choice.get("trade") if choice.get("trade") in TRADES else TASKS[key][3]}
                      for key, choice in task_choices.items() if key in TASKS}
    if area_keys is not None:
        row.areas_json = areas.clean_keys(area_keys) or None
    db.flush()
    audit.record(db, action="weather_settings_saved", entity="weather_settings", entity_id=row.id, building_id=building_id,
                 actor_name=f"person:{person_id}" if person_id else None, before=before,
                 after={"enabled": row.enabled, "min_level": row.min_level, "notify_residents": row.notify_residents,
                        "tasks": row.tasks_json, "areas": row.areas_json})
    return row


# ---- warnings ----------------------------------------------------------------------------
def store(db: Session, item: WeatherWarningItem) -> WeatherWarning:
    row = db.scalar(select(WeatherWarning).where(WeatherWarning.external_id == item.external_id))
    if row is None:
        row = WeatherWarning(external_id=item.external_id[:100], source="ims", hazard=item.hazard, level=item.level,
                             advance=item.advance, title=item.title[:300], text=item.text, areas_json=[item.areas_text],
                             starts_at=item.starts_at, ends_at=item.ends_at, published_at=item.published_at)
        db.add(row)
        db.flush()
    return row


def is_relevant(warning: WeatherWarning, now: datetime) -> bool:
    return (warning.hazard in HAZARD_HE and warning.hazard != "other" and warning.starts_at is not None
            and warning.ends_at is not None and ensure_utc(warning.ends_at) > now)


def poll(db: Session, now: datetime | None = None) -> dict:
    """Read the feed and run what is due. Safe to call any number of times."""
    now = ensure_utc(now or utcnow())
    items = factory.get_weather().fetch_warnings()
    stored = [store(db, item) for item in items]
    runs = 0
    relevant = [w for w in stored if is_relevant(w, now)]
    relevant.sort(key=lambda w: (-LEVEL_ORDER.get(w.level, 0), w.id))          # the strongest warning of an event first
    for building in common.billable_buildings(db):
        for warning in relevant:
            runs += run_for_building(db, building, warning, now) is not None
    return {"warnings": len(stored), "relevant": len(relevant), "runs": runs}


def _when(warning: WeatherWarning) -> str:
    start, end = to_local(warning.starts_at), to_local(warning.ends_at)
    if start.date() == end.date():
        return f"ביום {start.day}.{start.month} בין {start:%H:%M} ל-{end:%H:%M}"
    return f"מ-{start.day}.{start.month} בשעה {start:%H:%M} עד {end.day}.{end.month} בשעה {end:%H:%M}"


def describe(warning: WeatherWarning) -> str:
    kind = "התראה מוקדמת" if warning.advance else "אזהרה"
    return (f"השירות המטאורולוגי פרסם {kind} {LEVEL_HE.get(warning.level, warning.level)} על "
            f"{HAZARD_HE.get(warning.hazard, warning.hazard)} באזור הבניין, {_when(warning)}.")


def run_for_building(db: Session, building: Building, warning: WeatherWarning, now: datetime) -> WeatherRun | None:
    """Run the building's checklist for this warning unless it already ran for the same
    hazard and day. Returns the new run, or None when nothing was done."""
    config = view(db, building)
    if not config["enabled"]:
        return None
    if not config["areas"]:
        notify.to_owner(db, "weather_area_unknown",
                        f"לא ידוע לאיזה אזור אזהרות שייך הבניין (העיר \"{building.city}\" אינה ברשימה). "
                        "עד שייבחר אזור במסך ההכנה למזג אוויר, אזהרות מזג אוויר לא יפעילו דבר בבניין הזה.",
                        building_id=building.id, dedupe_key=f"weather_area_unknown:{building.id}")
        return None
    if not areas.matches(config["areas"], " ".join(warning.areas_json or [])):
        return None
    if LEVEL_ORDER.get(warning.level, 0) < LEVEL_ORDER[config["min_level"]]:
        return None
    event_date = to_local(warning.starts_at).date()
    try:
        with db.begin_nested():
            run = WeatherRun(building_id=building.id, hazard=warning.hazard, event_date=event_date, level=warning.level,
                             warning_id=warning.id, ticket_ids_json=[])
            db.add(run)
            db.flush()
    except IntegrityError:
        return _maybe_upgrade(db, building, warning, event_date)
    opened, skipped = [], []
    for task in config["tasks"]:
        if not task["enabled"] or warning.hazard not in task["hazards"]:
            continue
        existing = _open_task_ticket(db, building.id, task["key"])
        if existing is not None:
            skipped.append((task, existing))
            continue
        opened.append((task, _open_task(db, building, task, warning, run)))
    run.ticket_ids_json = [ticket.id for _, ticket in opened]
    lines = [describe(warning), "מה המערכת עושה:"]
    for task, ticket in opened:
        lines.append(f"- נפתחה קריאה {ticket.id}: {task['title']}.")
    for task, ticket in skipped:
        lines.append(f"- {task['title']}: כבר יש קריאה פתוחה ({ticket.id}), לא נפתחה נוספת.")
    if opened or skipped:
        lines.append("כל קריאה עוברת במסלול הרגיל: עבודה במסגרת חוזה שירות או עד התקרה המיידית של הבניין יוצאת לבעל המקצוע, "
                     "וכל עבודה אחרת ממתינה להצעת מחיר ולאישור הנציגות.")
    else:
        lines.append("- לא נפתחו קריאות: לבניין לא הוגדרו משימות הכנה לסוג האזהרה הזה. אפשר להגדיר אותן במסך \"הכנה למזג אוויר\".")
    residents = 0
    if config["notify_residents"]:
        residents = notify.to_residents(db, building, f"צפויים {HAZARD_HE[warning.hazard]}",
                                        f"{describe(warning)} {RESIDENT_ADVICE.get(warning.hazard, '')}".strip())
        lines.append(f"נשלחה הודעה לדיירים ({residents}).")
    else:
        lines.append("לא נשלחה הודעה לדיירים (הנציגות לא הפעילה הודעות כאלה).")
    run.summary = "\n".join(lines)
    db.flush()
    text = "\n".join(lines)
    notify.to_committee(db, building.id, text)
    notify.to_owner(db, "weather_preparation", text, building_id=building.id,
                    detail={"run_id": run.id, "warning_id": warning.id, "tickets": run.ticket_ids_json},
                    dedupe_key=f"weather_run:{run.id}")
    audit.record(db, action="weather_preparation_run", entity="weather_runs", entity_id=run.id, building_id=building.id,
                 actor_name="system", after={"hazard": warning.hazard, "level": warning.level, "event_date": event_date.isoformat(),
                                             "tickets": run.ticket_ids_json, "residents_messaged": residents})
    return run


def _maybe_upgrade(db: Session, building: Building, warning: WeatherWarning, event_date) -> None:
    """The same event again. When its level went UP, one short update goes out; no new tasks."""
    run = db.scalar(select(WeatherRun).where(WeatherRun.building_id == building.id, WeatherRun.hazard == warning.hazard,
                                             WeatherRun.event_date == event_date))
    if run is None or LEVEL_ORDER.get(warning.level, 0) <= LEVEL_ORDER.get(run.level, 0):
        return None
    if scheduler.claim_in_session(db, "weather_upgrade", f"weather_upgrade:{run.id}:{warning.level}"):
        run.level = warning.level
        text = (f"עדכון: רמת האזהרה עלתה. {describe(warning)} משימות ההכנה שנפתחו קודם נשארות בתוקף; לא נפתחו משימות נוספות.")
        notify.to_committee(db, building.id, text)
        notify.to_owner(db, "weather_preparation", text, building_id=building.id, dedupe_key=f"weather_upgrade:{run.id}:{warning.level}")
    return None


def _open_task_ticket(db: Session, building_id: int, task_key: str) -> Ticket | None:
    for ticket in tickets.open_tickets(db, building_id):
        opened = tickets.last_event(db, ticket.id, "opened")
        if opened is not None and (opened.data_json or {}).get("weather_task") == task_key:
            return ticket
    return None


def _open_task(db: Session, building: Building, task: dict, warning: WeatherWarning, run: WeatherRun) -> Ticket:
    from app.dispatch import jobs as dispatch_jobs

    description = f"{task['title']} (הכנה לקראת {HAZARD_HE[warning.hazard]}, {_when(warning)})."
    ticket = tickets.create(db, building.id, category=task["trade"], description=description, location=task["where"],
                            source="weather", extra={"weather_task": task["key"], "weather_run_id": run.id})
    carried = dispatch_jobs.intake(db, ticket)
    return carried


def recent(db: Session, building_id: int, limit: int = 10) -> list[dict]:
    rows = db.scalars(select(WeatherRun).where(WeatherRun.building_id == building_id).order_by(WeatherRun.id.desc()).limit(limit))
    return [{"run_id": r.id, "hazard": r.hazard, "hazard_he": HAZARD_HE.get(r.hazard, r.hazard), "level": r.level,
             "level_he": LEVEL_HE.get(r.level, r.level), "event_date": r.event_date, "ticket_ids": list(r.ticket_ids_json or []),
             "summary": r.summary, "created_at": r.created_at} for r in rows]
