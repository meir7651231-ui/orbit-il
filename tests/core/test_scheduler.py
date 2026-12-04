"""Acceptance criterion 8: a job with the same run_key never runs twice."""
from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.core import models as m
from app.core import scheduler
from tests.conftest import fresh


def test_same_run_key_runs_once(db):
    calls = []
    assert scheduler.run_once("monthly_charges", "monthly_charges:2027-01", lambda: calls.append(1)) is True
    assert scheduler.run_once("monthly_charges", "monthly_charges:2027-01", lambda: calls.append(1)) is False
    assert calls == [1]
    job = db.scalar(select(m.Job))
    assert (job.name, job.run_key, job.status) == ("monthly_charges", "monthly_charges:2027-01", m.JobStatus.DONE)
    assert job.started_at is not None and job.finished_at is not None
    # a different key (the next month) does run
    assert scheduler.run_once("monthly_charges", "monthly_charges:2027-02", lambda: calls.append(2)) is True
    assert calls == [1, 2]


def test_concurrent_runs_with_same_key_run_once(db):
    calls, errors = [], []
    start = threading.Barrier(8)

    def worker():
        start.wait()
        try:
            scheduler.run_once("race", "race:2027-01", lambda: calls.append(threading.get_ident()))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(calls) == 1
    assert db.scalar(select(func.count()).select_from(m.Job)) == 1
    assert db.scalar(select(m.Job)).status == m.JobStatus.DONE


def test_failed_job_is_recorded_and_not_repeated_unless_asked(db):
    calls = []

    def boom():
        calls.append("boom")
        raise ValueError("no bank file")

    with pytest.raises(ValueError):
        scheduler.run_once("close_month", "close_month:2027-01", boom)
    job = db.scalar(select(m.Job))
    assert job.status == m.JobStatus.FAILED and "no bank file" in job.error
    assert scheduler.run_once("close_month", "close_month:2027-01", lambda: calls.append("again")) is False
    assert scheduler.run_once("close_month", "close_month:2027-01", lambda: calls.append("retry"), retry_failed=True) is True
    assert calls == ["boom", "retry"]
    fresh(db)
    assert db.scalar(select(m.Job)).status == m.JobStatus.DONE
    # a finished job is not repeated even with retry_failed
    assert scheduler.run_once("close_month", "close_month:2027-01", lambda: calls.append("x"), retry_failed=True) is False


def test_scheduled_job_runs_once_per_period(db, monkeypatch):
    calls = []
    monkeypatch.setitem(scheduler._handlers, "create_monthly_charges", lambda session, now: calls.append(now))
    december = datetime(2026, 12, 25, 6, 0, tzinfo=UTC)
    assert scheduler.run_scheduled("create_monthly_charges", december) is True
    assert scheduler.run_scheduled("create_monthly_charges", december.replace(hour=9)) is False
    assert scheduler.run_scheduled("create_monthly_charges", datetime(2027, 1, 25, 6, 0, tzinfo=UTC)) is True
    assert len(calls) == 2
    assert set(db.scalars(select(m.Job.run_key))) == {"create_monthly_charges:2026-12", "create_monthly_charges:2027-01"}


def test_schedule_lists_all_jobs_of_plan_5_4_and_unhandled_jobs_are_skipped(db, monkeypatch):
    expected = {"create_monthly_charges", "charge_recurring", "send_payment_requests", "retry_failed_charges",
                "debt_ladder", "collection_status_to_committee", "ticket_sla_watch", "quote_followups",
                "recurring_tasks_open", "vendor_day_reminders", "monthly_close_and_report", "company_invoices",
                "vendor_license_expiry_watch", "outbox_dispatch", "anonymize_closed_buildings"}
    # Edited by package 5 (docs/changes.md): the schedule is the 15 jobs of plan 5.4 plus exactly one addition,
    # emergency_escalation_watch (the 5/10/15-minute emergency timers need a job that runs every minute).
    # Edited by package 8 (docs/changes.md): one more addition, purge_expired_leads (the lead retention promised
    # on the landing page); and every job has a handler now, so "a job with no handler is skipped" is checked by
    # taking the handler of anonymize_closed_buildings away for the length of this test.
    # Edited by package 10 (docs/changes.md): two more additions, weather_warnings_poll and inspection_calendar_watch.
    assert {spec.name for spec in scheduler.SCHEDULE} == expected | {"emergency_escalation_watch", "purge_expired_leads",
                                                                    "weather_warnings_poll", "inspection_calendar_watch"}
    assert "outbox_dispatch" in scheduler.registered_jobs()
    assert set(scheduler.registered_jobs()) == {spec.name for spec in scheduler.SCHEDULE}, "every scheduled job has a body"
    monkeypatch.delitem(scheduler._handlers, "anonymize_closed_buildings")
    assert scheduler.run_scheduled("anonymize_closed_buildings") is False
    assert db.scalar(select(func.count()).select_from(m.Job)) == 0
    with pytest.raises(KeyError):
        scheduler.job("not_in_the_plan")


def test_apscheduler_starts_with_every_job():
    try:
        running = scheduler.start_scheduler()
        assert {job.id for job in running.get_jobs()} == {spec.name for spec in scheduler.SCHEDULE}
        trigger = str(running.get_job("create_monthly_charges").trigger)
        assert "day='25'" in trigger and "hour='8'" in trigger
    finally:
        scheduler.shutdown_scheduler()
