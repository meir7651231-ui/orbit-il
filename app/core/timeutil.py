"""Time helpers: UTC clock (overridable for simulations), Israel local time,
the proactive-message window (plan 5.4) and Hebrew date formatting (fields.json formats).

All timestamps are stored in UTC and displayed in Asia/Jerusalem.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyluach import dates as _hdates

from app.core.config import get_settings

_clock: Callable[[], datetime] | None = None


# ----------------------------------------------------------------------------
# Clock
# ----------------------------------------------------------------------------
def utcnow() -> datetime:
    """Current time, timezone-aware UTC. Use this everywhere instead of datetime.now()."""
    if _clock is not None:
        return ensure_utc(_clock())
    return datetime.now(UTC)


def set_clock(fn: Callable[[], datetime] | None) -> None:
    """Replace the clock (simulations, tests). Pass None to restore the real clock."""
    global _clock
    _clock = fn


@contextmanager
def frozen_time(moment: datetime) -> Iterator[None]:
    """Context manager that freezes utcnow() at `moment` (naive values are local time)."""
    previous = _clock
    fixed = ensure_utc(moment if moment.tzinfo else moment.replace(tzinfo=local_tz()))
    set_clock(lambda: fixed)
    try:
        yield
    finally:
        set_clock(previous)


def ensure_utc(dt: datetime) -> datetime:
    """Naive datetimes are taken as UTC; aware ones are converted."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def local_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().TIMEZONE)


def to_local(dt: datetime) -> datetime:
    return ensure_utc(dt).astimezone(local_tz())


def local_now() -> datetime:
    return to_local(utcnow())


def local_today() -> date:
    return local_now().date()


def local_to_utc(d: date, t: time = time(0, 0)) -> datetime:
    return datetime.combine(d, t, tzinfo=local_tz()).astimezone(UTC)


# ----------------------------------------------------------------------------
# Shabbat, holidays and the proactive-message window
# ----------------------------------------------------------------------------
def is_rest_day(d: date) -> bool:
    """Saturday, or a Jewish holiday on which work is not done (Israel calendar)."""
    if d.weekday() == 5:
        return True
    g = _hdates.GregorianDate(d.year, d.month, d.day)
    return g.festival(israel=True, include_working_days=False) is not None


def holiday_name(d: date) -> str | None:
    g = _hdates.GregorianDate(d.year, d.month, d.day)
    return g.festival(israel=True, include_working_days=False, hebrew=True)


def is_proactive_allowed(dt: datetime | None = None) -> bool:
    """True when a proactive (system-initiated, non-emergency) message may be sent.

    Allowed only 08:00-21:00 local time, not on Shabbat or a holiday, and not from
    14:00 on the eve of one. Simplification (documented in docs/wp2-handoff.md): the
    whole rest day is blocked; sending resumes at 08:00 on the next ordinary day
    rather than at nightfall.
    """
    s = get_settings()
    loc = to_local(dt or utcnow())
    d = loc.date()
    if is_rest_day(d):
        return False
    if loc.hour < s.QUIET_END_HOUR or loc.hour >= s.QUIET_START_HOUR:
        return False
    if is_rest_day(d + timedelta(days=1)) and loc.hour >= s.SHABBAT_EVE_START_HOUR:
        return False
    return True


def next_allowed_send_time(dt: datetime | None = None) -> datetime:
    """Earliest moment >= dt at which a proactive message may be sent (UTC)."""
    s = get_settings()
    start = ensure_utc(dt or utcnow())
    if is_proactive_allowed(start):
        return start
    d = to_local(start).date()
    for offset in range(0, 15):
        day = d + timedelta(days=offset)
        candidate = local_to_utc(day, time(s.QUIET_END_HOUR, 0))
        if candidate >= start and is_proactive_allowed(candidate):
            return candidate
    raise RuntimeError("no allowed send time found within 15 days")  # pragma: no cover


# ----------------------------------------------------------------------------
# Hebrew formatting (formats defined in 01-legal/fields.json)
# ----------------------------------------------------------------------------
HEBREW_MONTHS = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
                 "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]
# Python weekday(): Monday=0 ... Sunday=6
HEBREW_WEEKDAYS = ["יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "יום שישי", "יום שבת", "יום ראשון"]


def format_date(value: date | datetime) -> str:
    """D.M.YYYY in local time."""
    if isinstance(value, datetime):
        value = to_local(value).date()
    return f"{value.day}.{value.month}.{value.year}"


def format_datetime(value: datetime) -> str:
    """'יום שלישי, 12.1.2027, בשעה 20:00' in local time."""
    loc = to_local(value)
    return f"{HEBREW_WEEKDAYS[loc.weekday()]}, {loc.day}.{loc.month}.{loc.year}, בשעה {loc:%H:%M}"


def format_period(period: str) -> str:
    """'2027-01' -> 'ינואר 2027'."""
    year, month = period.split("-")
    return f"{HEBREW_MONTHS[int(month) - 1]} {int(year)}"


def period_of(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"
