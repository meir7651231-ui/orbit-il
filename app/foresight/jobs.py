"""The two scheduled jobs of feature 2 (package 10; additions to plan 5.4, docs/changes.md).

    weather_warnings_poll       every 15 minutes (the feed's own <ttl>); run_key per quarter hour.
                                Does nothing unless WEATHER_POLL_ENABLED is true. A feed that
                                cannot be read is not a failed job: the owner is told once a day
                                and the next quarter hour tries again.
    inspection_calendar_watch   daily at 07:15, after recurring_tasks_open (07:00) opened the
                                tickets that are due.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from app.adapters._http import ProviderError
from app.agent import handoff
from app.core import scheduler
from app.core.config import get_settings
from app.core.timeutil import to_local
from app.foresight import inspections, weather

log = logging.getLogger(__name__)


@scheduler.job("weather_warnings_poll")
def weather_warnings_poll(db: Session, now: datetime) -> dict | None:
    if not get_settings().WEATHER_POLL_ENABLED:
        return None
    try:
        return weather.poll(db, now)
    except (ProviderError, RuntimeError, OSError) as exc:
        log.warning("weather feed could not be read: %s", exc)
        handoff.alert_owner(db, "weather_feed_unavailable",
                            f"לא ניתן היה לקרוא את הזנת אזהרות מזג האוויר ({type(exc).__name__}). ננסה שוב בעוד רבע שעה.",
                            dedupe_key=f"weather_feed:{to_local(now).date().isoformat()}")
        return None


@scheduler.job("inspection_calendar_watch")
def inspection_calendar_watch(db: Session, now: datetime) -> dict:
    return inspections.watch(db, now)
