"""Acceptance criterion 9: a proactive message created on Shabbat or after 21:00 stays
queued until the allowed window; an emergency message is sent immediately."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.adapters import factory
from app.core import messaging, scheduler, timeutil
from app.core import models as m
from tests.conftest import fresh

IL = ZoneInfo("Asia/Jerusalem")
PHONE = "+972501112233"


def local(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IL)


# 2026-12-05 is a Saturday; 2026-12-04 a Friday; 2026-12-07 a Monday; 2027-04-22 is Pesach.
SATURDAY_NOON = local(2026, 12, 5, 12)
MONDAY_NOON = local(2026, 12, 7, 12)
MONDAY_LATE = local(2026, 12, 7, 21, 30)


@pytest.mark.parametrize("moment,allowed", [
    (MONDAY_NOON, True),
    (local(2026, 12, 7, 8, 0), True),
    (local(2026, 12, 7, 7, 59), False),
    (local(2026, 12, 7, 20, 59), True),
    (local(2026, 12, 7, 21, 0), False),
    (local(2026, 12, 4, 13, 59), True),       # Friday before 14:00
    (local(2026, 12, 4, 14, 0), False),       # Friday from 14:00
    (SATURDAY_NOON, False),
    (local(2026, 12, 5, 20, 0), False),       # Saturday evening: still blocked (conservative)
    (local(2026, 12, 6, 9, 0), True),         # Sunday
    (local(2027, 4, 21, 15, 0), False),       # eve of Pesach, afternoon
    (local(2027, 4, 22, 12, 0), False),       # Pesach
    (local(2026, 9, 21, 12, 0), False),       # Yom Kippur
])
def test_proactive_window(moment, allowed):
    assert timeutil.is_proactive_allowed(moment) is allowed


def test_next_allowed_send_time():
    assert timeutil.next_allowed_send_time(MONDAY_NOON) == MONDAY_NOON
    assert timeutil.next_allowed_send_time(MONDAY_LATE).astimezone(IL) == local(2026, 12, 8, 8)
    assert timeutil.next_allowed_send_time(SATURDAY_NOON).astimezone(IL) == local(2026, 12, 6, 8)
    assert timeutil.next_allowed_send_time(local(2026, 12, 4, 16)).astimezone(IL) == local(2026, 12, 6, 8)
    assert timeutil.next_allowed_send_time(local(2026, 12, 7, 3)).astimezone(IL) == local(2026, 12, 7, 8)


@pytest.mark.parametrize("created_at,release_at", [
    (SATURDAY_NOON, local(2026, 12, 6, 8)),       # created on Shabbat
    (MONDAY_LATE, local(2026, 12, 8, 8)),         # created after 21:00
])
def test_proactive_message_waits_for_the_window(db, created_at, release_at):
    provider = factory.get_messaging()
    with timeutil.frozen_time(created_at):
        row = messaging.send_text(db, PHONE, "תזכורת: התשלום החודשי עדיין פתוח")
        db.commit()
        assert row.status == m.OutboxStatus.QUEUED and row.sent_at is None and row.attempts == 0
        assert row.not_before.astimezone(IL) == release_at
        assert provider.sent == []
        # the dispatcher runs every minute and must keep holding the message
        assert scheduler.run_scheduled("outbox_dispatch") is True
        fresh(db)
        assert db.get(m.Outbox, row.id).status == m.OutboxStatus.QUEUED and provider.sent == []

    with timeutil.frozen_time(release_at.replace(minute=1)):
        scheduler.run_scheduled("outbox_dispatch")
        fresh(db)
        sent = db.get(m.Outbox, row.id)
        assert sent.status == m.OutboxStatus.SENT and sent.provider_message_id and sent.attempts == 1
        assert sent.sent_at.astimezone(IL) == release_at.replace(minute=1)
        assert [s["to"] for s in provider.sent] == [PHONE]


@pytest.mark.parametrize("created_at", [SATURDAY_NOON, MONDAY_LATE, local(2026, 9, 21, 3)])
def test_emergency_message_is_sent_immediately(db, created_at):
    provider = factory.get_messaging()
    with timeutil.frozen_time(created_at):
        row = messaging.send_text(db, PHONE, "קריאת חירום: הצפה בחניון ברחוב הדקל 12", emergency=True)
        db.commit()
        assert row.status == m.OutboxStatus.SENT and row.priority == m.OutboxPriority.EMERGENCY
        assert row.sent_at.astimezone(IL) == created_at
        assert len(provider.sent) == 1


def test_reply_and_proactive_in_window_are_sent_immediately(db):
    with timeutil.frozen_time(SATURDAY_NOON):
        reply = messaging.send_text(db, PHONE, "היתרה שלך: 350 ₪", proactive=False)     # answer to a resident
        assert reply.status == m.OutboxStatus.SENT
    with timeutil.frozen_time(MONDAY_NOON):
        template = messaging.send_template(db, PHONE, "payment_request", {"amount": "350"})
        document = messaging.send_document(db, PHONE, "buildings/1/receipts/r1.pdf", "קבלה")
        assert template.status == document.status == m.OutboxStatus.SENT
    db.commit()
    kinds = [s["kind"] for s in factory.get_messaging().sent]
    assert kinds == ["text", "template", "document"]


def test_queued_message_is_rechecked_at_dispatch_time(db):
    """A row whose not_before has passed is still held if the moment of dispatch is not allowed."""
    with timeutil.frozen_time(MONDAY_NOON):
        row = m.Outbox(to_phone=PHONE, kind="text", payload_json={"body": "x"}, status="queued",
                       proactive=True, not_before=timeutil.utcnow())
        db.add(row)
        db.commit()
    with timeutil.frozen_time(SATURDAY_NOON.replace(day=12)):
        assert messaging.dispatch_due(db) == 0
        db.commit()
        assert row.status == m.OutboxStatus.QUEUED and row.not_before.astimezone(IL) == local(2026, 12, 13, 8)


def test_failed_send_is_retried_then_marked_failed(db):
    provider = factory.get_messaging()
    provider.fail_next = 2
    with timeutil.frozen_time(MONDAY_NOON):
        row = messaging.send_text(db, PHONE, "הודעה")
        assert row.status == m.OutboxStatus.QUEUED and row.attempts == 1 and "scripted" in row.last_error
        messaging.dispatch_due(db)
        assert row.status == m.OutboxStatus.QUEUED and row.attempts == 2
        messaging.dispatch_due(db)
        assert row.status == m.OutboxStatus.SENT and row.attempts == 3 and row.last_error is None

        provider.fail_next = 99
        doomed = messaging.send_text(db, PHONE, "הודעה שנכשלת")
        for _ in range(10):
            messaging.dispatch_due(db)
        assert doomed.status == m.OutboxStatus.FAILED and doomed.attempts == messaging.MAX_ATTEMPTS


def test_mock_messaging_writes_outbox_table_and_jsonl(db, tmp_root):
    with timeutil.frozen_time(MONDAY_NOON):
        messaging.send_text(db, PHONE, "דרך התור")
        db.commit()
    factory.get_messaging().send_text("+972509998877", "קריאה ישירה לספק")     # direct provider call
    fresh(db)
    rows = db.scalars(select(m.Outbox).order_by(m.Outbox.id)).all()
    assert [(r.to_phone, r.status) for r in rows] == [(PHONE, m.OutboxStatus.SENT), ("+972509998877", m.OutboxStatus.SENT)]
    lines = [json.loads(line) for line in (tmp_root / "var" / "outbox.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(line["to"], line["payload"]["body"]) for line in lines] == [(PHONE, "דרך התור"), ("+972509998877", "קריאה ישירה לספק")]
    assert lines[0]["outbox_id"] == rows[0].id
