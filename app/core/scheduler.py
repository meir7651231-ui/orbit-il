"""Scheduled jobs: APScheduler inside the web process, with the `jobs` table as a
guard so a job with the same run_key never runs twice (two workers, a restart, a
manual re-run).

Package 2 owns the mechanism and the schedule table of plan 5.4. Later packages
register the job bodies by name:

    from app.core.scheduler import job

    @job("create_monthly_charges")
    def create_monthly_charges(db, now): ...     # db: Session (committed for you), now: UTC datetime

A scheduled name with no registered handler is skipped (logged, nothing recorded).
Only `outbox_dispatch` is implemented here.
"""
from __future__ import annotations

import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import db as core_db
from app.core.models import Job, JobStatus
from app.core.timeutil import to_local, utcnow

log = logging.getLogger(__name__)

Handler = Callable[[Session, datetime], object]


# ----------------------------------------------------------------------------
# run_key guard
# ----------------------------------------------------------------------------
def claim(name: str, run_key: str, *, retry_failed: bool = False) -> bool:
    """Atomically claim a run_key in its own transaction. False = already claimed."""
    session = core_db.new_session()
    try:
        core_db.begin_immediate(session)
        session.add(Job(name=name, run_key=run_key, status=JobStatus.RUNNING, started_at=utcnow()))
        try:
            session.commit()
            return True
        except IntegrityError:
            session.rollback()
        if retry_failed:
            core_db.begin_immediate(session)
            existing = session.scalar(select(Job).where(Job.run_key == run_key).with_for_update())
            if existing is not None and existing.status == JobStatus.FAILED:
                existing.status, existing.started_at = JobStatus.RUNNING, utcnow()
                existing.finished_at, existing.error = None, None
                session.commit()
                return True
        return False
    finally:
        session.close()


def claim_in_session(db: Session, name: str, run_key: str) -> bool:
    """Claim a run_key inside the caller's transaction (used for webhook idempotency).
    The claim disappears if the caller rolls back."""
    try:
        with db.begin_nested():
            db.add(Job(name=name, run_key=run_key, status=JobStatus.DONE, started_at=utcnow(), finished_at=utcnow()))
        return True
    except IntegrityError:
        return False


# Called when a scheduled job fails: fn(name, run_key, error_text). Package 8 registers the WhatsApp
# alert to the owner here (app.dashboard.owner_push). A handler must never raise.
failure_handlers: list[Callable[[str, str, str], object]] = []


def _notify_failure(name: str, run_key: str, error: str) -> None:
    for handler in list(failure_handlers):
        try:
            handler(name, run_key, error)
        except Exception:  # noqa: BLE001 - an alert that fails must not hide the original failure
            log.exception("failure handler for job %s raised", name)


def _finish(run_key: str, status: JobStatus, error: str | None = None) -> None:
    with core_db.session_scope(immediate=True) as session:
        row = session.scalar(select(Job).where(Job.run_key == run_key))
        if row is not None:
            row.status, row.finished_at, row.error = status, utcnow(), error


def run_once(name: str, run_key: str, fn: Callable[[], object], *, retry_failed: bool = False) -> bool:
    """Run fn() unless this run_key already ran. Returns True if fn ran successfully,
    False if it was skipped. A failure is recorded in jobs.error and re-raised."""
    if not claim(name, run_key, retry_failed=retry_failed):
        log.info("job %s skipped: run_key %s already used", name, run_key)
        return False
    try:
        fn()
    except Exception as exc:
        _finish(run_key, JobStatus.FAILED, traceback.format_exc()[-4000:])
        _notify_failure(name, run_key, f"{type(exc).__name__}: {exc}"[:1000])
        raise
    _finish(run_key, JobStatus.DONE)
    return True


# ----------------------------------------------------------------------------
# Schedule (plan 5.4). Times are Asia/Jerusalem.
# ----------------------------------------------------------------------------
def _monthly(now: datetime) -> str:
    return to_local(now).strftime("%Y-%m")


def _daily(now: datetime) -> str:
    return to_local(now).strftime("%Y-%m-%d")


def _hourly(now: datetime) -> str:
    return to_local(now).strftime("%Y-%m-%dT%H")


def _quarter_hour(now: datetime) -> str:
    local = to_local(now)
    return f"{local:%Y-%m-%dT%H}:{local.minute // 15 * 15:02d}"


def _weekly(now: datetime) -> str:
    year, week, _ = to_local(now).isocalendar()
    return f"{year}-W{week:02d}"


@dataclass(frozen=True)
class JobSpec:
    name: str
    cron: dict                                        # APScheduler CronTrigger arguments
    key: Callable[[datetime], str] | None = None      # None = no run_key guard (idempotent by design)


SCHEDULE: list[JobSpec] = [
    JobSpec("create_monthly_charges", {"day": 25, "hour": 8, "minute": 0}, _monthly),
    JobSpec("charge_recurring", {"day": 1, "hour": 9, "minute": 0}, _monthly),
    JobSpec("send_payment_requests", {"day": 1, "hour": 10, "minute": 0}, _monthly),
    JobSpec("retry_failed_charges", {"hour": 9, "minute": 30}, _daily),
    JobSpec("debt_ladder", {"hour": 10, "minute": 0}, _daily),
    JobSpec("collection_status_to_committee", {"day": 10, "hour": 9, "minute": 0}, _monthly),
    JobSpec("ticket_sla_watch", {"minute": 5}, _hourly),
    JobSpec("quote_followups", {"minute": 10}, _hourly),
    JobSpec("recurring_tasks_open", {"hour": 7, "minute": 0}, _daily),
    JobSpec("vendor_day_reminders", {"hour": 7, "minute": 30}, _daily),
    JobSpec("monthly_close_and_report", {"day": 3, "hour": 8, "minute": 0}, _monthly),
    JobSpec("company_invoices", {"day": 1, "hour": 8, "minute": 30}, _monthly),
    JobSpec("vendor_license_expiry_watch", {"day_of_week": "sun", "hour": 8, "minute": 0}, _weekly),
    JobSpec("outbox_dispatch", {"minute": "*"}, None),
    JobSpec("anonymize_closed_buildings", {"hour": 3, "minute": 0}, _daily),
    # ADDITION to plan 5.4 by package 5 (docs/changes.md): the 5 / 10 / 15 minute timers of an
    # emergency dispatch (plan 4.5 step 6) need a tick every minute; no job of 5.4 runs that often
    # except outbox_dispatch. No run_key: every step is recorded and never repeated.
    JobSpec("emergency_escalation_watch", {"minute": "*"}, None),
    # ADDITION to plan 5.4 by package 8 (docs/changes.md): the landing page's privacy notice promises
    # that a lead's details are deleted after LEAD_RETENTION_MONTHS (07-sales/landing/privacy.html).
    JobSpec("purge_expired_leads", {"hour": 3, "minute": 30}, _daily),
    # ADDITIONS to plan 5.4 by package 10 (docs/changes.md): the official weather-warning feed is read every
    # 15 minutes (its own refresh time), and the periodic-inspection calendar is checked every morning after
    # recurring_tasks_open. Bodies: app/foresight/jobs.py.
    JobSpec("weather_warnings_poll", {"minute": "*/15"}, _quarter_hour),
    JobSpec("inspection_calendar_watch", {"hour": 7, "minute": 15}, _daily),
]
SPECS: dict[str, JobSpec] = {spec.name: spec for spec in SCHEDULE}

_handlers: dict[str, Handler] = {}


def job(name: str) -> Callable[[Handler], Handler]:
    """Register the body of a scheduled job. The name must appear in SCHEDULE."""
    if name not in SPECS:
        raise KeyError(f"unknown job name {name!r}; add it to SCHEDULE (and to plan 5.4) first")

    def decorator(fn: Handler) -> Handler:
        _handlers[name] = fn
        return fn

    return decorator


def registered_jobs() -> dict[str, Handler]:
    return dict(_handlers)


def run_scheduled(name: str, now: datetime | None = None) -> bool:
    """Run one scheduled job now (the scheduler calls this; so can scripts and tests).
    Returns True if the handler ran."""
    spec = SPECS[name]
    handler = _handlers.get(name)
    if handler is None:
        log.debug("job %s has no handler yet; skipped", name)
        return False
    now = now or utcnow()

    def body() -> None:
        with core_db.session_scope() as session:
            handler(session, now)

    if spec.key is None:
        body()
        return True
    return run_once(name, f"{name}:{spec.key(now)}", body)


@job("outbox_dispatch")
def _outbox_dispatch(db: Session, now: datetime) -> None:
    from app.core import messaging

    messaging.dispatch_due(db, now)


# ----------------------------------------------------------------------------
# APScheduler wiring
# ----------------------------------------------------------------------------
_scheduler = None


def _safe_run(name: str) -> None:
    try:
        run_scheduled(name)
    except Exception as exc:  # noqa: BLE001 - recorded in jobs.error; never kill the scheduler thread
        log.exception("scheduled job %s failed", name)
        if SPECS[name].key is None:      # jobs without a run_key are not recorded by run_once: alert once an hour
            _notify_failure(name, f"{name}:{_hourly(utcnow())}", f"{type(exc).__name__}: {exc}"[:1000])


SCHEDULER_LOCK_ID = 7_265_112_008            # an arbitrary constant: the advisory lock "the scheduler runs here"
_singleton = None                             # the connection / file that holds the lock for the life of the process


def _acquire_singleton() -> bool:
    """Only ONE process may run the scheduled jobs (package 8). SCHEDULER_ENABLED=true in two
    processes (a second instance, --workers 2, an overlapping deploy) must not double the timers.
    PostgreSQL: a session-level advisory lock on a dedicated connection, released when the
    process dies. SQLite (one machine): an exclusive lock on a file in VAR_DIR."""
    global _singleton
    if _singleton is not None:
        return True
    engine = core_db.get_engine()
    if engine.dialect.name == "postgresql":
        from sqlalchemy import text

        conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        if conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": SCHEDULER_LOCK_ID}).scalar():
            _singleton = conn
            return True
        conn.close()
        return False
    import fcntl

    from app.core.config import get_settings

    path = get_settings().var_path / "scheduler.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _singleton = handle
    return True


def _release_singleton() -> None:
    global _singleton
    if _singleton is not None:
        try:
            _singleton.close()            # closing the connection / the file releases the lock
        finally:
            _singleton = None


def start_scheduler():
    """Start APScheduler in a background thread (called from app startup when
    SCHEDULER_ENABLED=true). Returns None, and starts nothing, when another process
    already runs the scheduler."""
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    if not _acquire_singleton():
        log.warning("SCHEDULER_ENABLED is set but another process already runs the scheduler; not starting a second one")
        return None
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    from app.core.config import get_settings

    tz = get_settings().TIMEZONE
    scheduler = BackgroundScheduler(timezone=tz)
    for spec in SCHEDULE:
        scheduler.add_job(_safe_run, CronTrigger(timezone=tz, **spec.cron), args=[spec.name], id=spec.name,
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
    scheduler.start()
    _scheduler = scheduler
    return scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    _release_singleton()
