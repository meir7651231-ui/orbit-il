"""Outgoing messages: one queue (`outbox`) in front of the MessagingProvider.

ALL messages to residents, vendors and committee members should go through this
module, not straight to the provider, so the sending-window rule of plan 5.4 is
enforced in one place:

- proactive messages (system-initiated: payment requests, reminders, reports) are
  sent only 08:00-21:00 local time, never on Shabbat or a holiday nor from 14:00 on
  the eve of one. Outside the window the row stays `queued` with `not_before` set to
  the next allowed moment, and the `outbox_dispatch` job sends it then;
- emergency messages (emergency=True) are sent immediately, always;
- replies inside a conversation the other side started, and login codes, are not
  proactive (proactive=False) and are sent immediately.

The "הסר" rule (plan 2.7, added by package 4) is enforced here as well: a person whose
comms_level is essential_only gets only essential messages. Essential means: an emergency
message, a reply inside a conversation (proactive=False), or a message the caller marks
essential=True. When the caller does not say, a template is essential if its name is in
ESSENTIAL_TEMPLATES (billing) or starts with one of ESSENTIAL_TEMPLATE_PREFIXES (messages to
committee members and to the company owner about their role); everything else is not.
A non-essential message to such a person is stored with status `suppressed` and never
sent. The check runs when the message is queued and again when a waiting row is due.

Nothing here commits: the caller owns the transaction.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.mock_messaging import dispatching_outbox_id
from app.core.models import CommsLevel, Outbox, OutboxKind, OutboxPriority, OutboxStatus, Person
from app.core.timeutil import ensure_utc, is_proactive_allowed, next_allowed_send_time, utcnow

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5

# Billing messages ("הודעות חובה", plan 2.7): sent to essential_only people too.
ESSENTIAL_TEMPLATES = frozenset({
    "payment_request", "payment_receipt", "debt_reminder_1", "debt_reminder_2", "debt_notice",
    "debt_warning_letter", "recurring_charge_failed", "service_termination",
    # ADDITION (package 5, docs/changes.md): operational messages to vendors about work they were asked
    # to do. A vendor who is also a resident and wrote "הסר" must still get a work order or an emergency call.
    "vendor_quote_request", "vendor_quote_reminder", "vendor_work_order", "vendor_visit_reminder",
    "vendor_completion_request", "vendor_emergency_call", "vendor_document_expiry",
    # ADDITION (package 8): the two fallback templates of the real WhatsApp adapter (a free text or a
    # document that Meta refuses outside the 24-hour window). They carry a message that was already let through.
    "service_message", "document_delivery",
    # ADDITION (package 10): the reminder to a tradesperson about a periodic inspection and its certificate.
    "vendor_inspection_reminder",
})
# resident_welcome is NOT in the list: it is not a billing message. app.dashboard.lifecycle sends it once,
# with essential=True, to people who have not written to us yet (nobody can have asked for "הסר" before it).
# Messages to committee members and to the company owner about their role.
ESSENTIAL_TEMPLATE_PREFIXES = ("committee_", "owner_")
SUPPRESSED_NOTE = "suppressed: recipient comms_level=essential_only"


def is_essential(kind: str, payload: dict, *, proactive: bool = True, emergency: bool = False,
                 essential: bool | None = None) -> bool:
    if emergency or not proactive:
        return True
    if essential is not None:
        return essential
    if str(kind) == OutboxKind.TEMPLATE.value:
        name = str((payload or {}).get("template", ""))
        return name in ESSENTIAL_TEMPLATES or name.startswith(ESSENTIAL_TEMPLATE_PREFIXES)
    return False


def wants_essential_only(db: Session, phone: str) -> bool:
    level = db.scalar(select(Person.comms_level).where(Person.phone_e164 == phone))
    return level == CommsLevel.ESSENTIAL_ONLY


def _suppress(row: Outbox) -> None:
    row.status = OutboxStatus.SUPPRESSED
    row.last_error = SUPPRESSED_NOTE


def enqueue(db: Session, to_phone: str, kind: str, payload: dict, *, building_id: int | None = None,
            proactive: bool = True, emergency: bool = False, essential: bool | None = None,
            now: datetime | None = None) -> Outbox:
    """Queue a message and send it right away when the rules allow it. A non-essential
    message to a person who wrote "הסר" comes back with status `suppressed`."""
    now = ensure_utc(now or utcnow())
    immediate = emergency or not proactive
    kind = OutboxKind(kind)
    row = Outbox(
        to_phone=to_phone, kind=kind, payload_json=payload, status=OutboxStatus.QUEUED,
        attempts=0, building_id=building_id, proactive=proactive,
        priority=OutboxPriority.EMERGENCY if emergency else OutboxPriority.NORMAL,
        not_before=now if immediate else next_allowed_send_time(now),
        essential=is_essential(kind.value, payload, proactive=proactive, emergency=emergency, essential=essential),
    )
    db.add(row)
    if not row.essential and wants_essential_only(db, to_phone):
        _suppress(row)
        db.flush()
        return row
    db.flush()
    if row.not_before <= now:
        _deliver(db, row, now)
    return row


def send_text(db: Session, to_phone: str, body: str, **kwargs) -> Outbox:
    return enqueue(db, to_phone, "text", {"body": body}, **kwargs)


BUILDING_TEMPLATE_FIELDS = ("building_address", "bank_name", "bank_branch", "bank_account")


def with_building_fields(db: Session, building_id: int | None, params: dict) -> dict:
    """ADDITION (package 8): many approved templates name the building and its bank account
    ("params_missing_from_sender" of whatsapp_templates.json). They are the same for every
    message of a building, so they are added here once instead of in every sender. A value
    the sender passed is never overwritten."""
    if building_id is None or all(field in params for field in BUILDING_TEMPLATE_FIELDS):
        return params
    from app.core.models import Building

    building = db.get(Building, building_id)
    if building is None:
        return params
    extra = {"building_address": building.address, "bank_name": building.bank_name or "-",
             "bank_branch": building.bank_branch or "-", "bank_account": building.bank_account or "-"}
    return {**extra, **params}


def send_template(db: Session, to_phone: str, template: str, params: dict, **kwargs) -> Outbox:
    params = with_building_fields(db, kwargs.get("building_id"), params or {})
    return enqueue(db, to_phone, "template", {"template": template, "params": params}, **kwargs)


def send_document(db: Session, to_phone: str, file_path: str, caption: str = "", **kwargs) -> Outbox:
    return enqueue(db, to_phone, "document", {"file_path": file_path, "caption": caption}, **kwargs)


def _must_wait(row: Outbox, now: datetime) -> bool:
    if row.priority == OutboxPriority.EMERGENCY or not row.proactive:
        return False
    return not is_proactive_allowed(now)


def _deliver(db: Session, row: Outbox, now: datetime) -> bool:
    provider = factory.get_messaging()
    payload = row.payload_json or {}
    token = dispatching_outbox_id.set(row.id)
    row.attempts += 1
    try:
        if row.kind == OutboxKind.TEXT:
            message_id = provider.send_text(row.to_phone, payload["body"])
        elif row.kind == OutboxKind.TEMPLATE:
            message_id = provider.send_template(row.to_phone, payload["template"], payload.get("params", {}))
        else:
            message_id = provider.send_document(row.to_phone, payload["file_path"], payload.get("caption", ""))
    except Exception as exc:  # noqa: BLE001 - any provider failure means "retry later"
        row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
        if row.attempts >= MAX_ATTEMPTS:
            row.status = OutboxStatus.FAILED
        log.warning("outbox %s send failed (attempt %s): %s", row.id, row.attempts, row.last_error)
        db.flush()
        return False
    finally:
        dispatching_outbox_id.reset(token)
    row.status = OutboxStatus.SENT
    row.sent_at = now
    row.provider_message_id = message_id
    row.last_error = None
    db.flush()
    return True


def dispatch_due(db: Session, now: datetime | None = None, limit: int = 200) -> int:
    """Send queued rows whose time has come. Returns how many were sent.
    Called by the `outbox_dispatch` job every minute."""
    now = ensure_utc(now or utcnow())
    rows = db.scalars(
        select(Outbox)
        .where(Outbox.status == OutboxStatus.QUEUED, Outbox.not_before <= now)
        .order_by(Outbox.id)
        .limit(limit)
    ).all()
    rows.sort(key=lambda r: (r.priority != OutboxPriority.EMERGENCY, r.id))
    sent = 0
    for row in rows:
        if not row.essential and wants_essential_only(db, row.to_phone):
            _suppress(row)          # the person wrote "הסר" while the message was waiting
            continue
        if _must_wait(row, now):
            row.not_before = next_allowed_send_time(now)
            continue
        if _deliver(db, row, now):
            sent += 1
    db.flush()
    return sent
