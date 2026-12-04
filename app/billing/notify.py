"""Outgoing billing messages. Everything goes through app.core.messaging (sending
window, outbox). Messages to people are sent as WhatsApp templates: `template` is the
template name and `params` its named values, plus params["text"], the complete Hebrew
text (what the mock shows; package 4 submits templates with the same names to Meta).

Billing messages are "essential" (plan 2.7): they are sent to essential_only people too.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.billing import common
from app.core import messaging
from app.core.config import get_settings
from app.core.models import Outbox, Person

# Template names used by this package (package 4 defines the Meta wording for them).
T_PAYMENT_REQUEST = "payment_request"
T_RECEIPT = "payment_receipt"
T_REMINDER_1 = "debt_reminder_1"
T_REMINDER_2 = "debt_reminder_2"
T_NOTICE = "debt_notice"
T_WARNING_LETTER = "debt_warning_letter"
T_RECURRING_FAILED = "recurring_charge_failed"
T_COMMITTEE_STATUS = "committee_collection_status"
T_COMMITTEE_DEBT = "committee_debt_followup"
T_COMMITTEE_APPROVE_LETTER = "committee_approve_warning_letter"
T_COMMITTEE_CLAIM_FILE = "committee_claim_file_ready"
T_COMMITTEE_BATCH = "committee_payment_batch"
T_COMMITTEE_INVOICE = "committee_management_invoice"


def signature(automatic: bool = True) -> str:
    brand = get_settings().BRAND_NAME
    return f"{brand}, בשם נציגות הבניין" + (" (הודעה אוטומטית)" if automatic else "")


def send(db: Session, person: Person | None, template: str, text: str, params: dict | None = None, *,
         building_id: int | None = None, proactive: bool = True) -> Outbox | None:
    """Queue a template message to one person. None when the person has no phone."""
    if person is None or not person.phone_e164:
        return None
    payload = {**(params or {}), "text": text}
    return messaging.send_template(db, person.phone_e164, template, payload, building_id=building_id,
                                   proactive=proactive, essential=True)


def send_file(db: Session, person: Person | None, file_path: str, caption: str, *,
              building_id: int | None = None, proactive: bool = True) -> Outbox | None:
    if person is None or not person.phone_e164:
        return None
    return messaging.send_document(db, person.phone_e164, file_path, caption, building_id=building_id,
                                   proactive=proactive, essential=True)


def send_committee(db: Session, building_id: int, template: str, text: str, params: dict | None = None, *,
                   approvers_only: bool = True, file_path: str | None = None) -> list[Outbox]:
    """Message the committee members of a building (by default those who may approve)."""
    people = common.committee_people(db, building_id, approvers=approvers_only)
    if not people:
        people = common.committee_people(db, building_id)
    sent = []
    for person in people:
        row = send(db, person, template, text, params, building_id=building_id)
        if row is not None:
            sent.append(row)
            if file_path:
                send_file(db, person, file_path, "", building_id=building_id)
    return sent


def proof(rows: list[Outbox | None]) -> str | None:
    """Text stored in debt_actions.delivery_proof: which outbox rows carried the message."""
    ids = [str(row.id) for row in rows if row is not None]
    return ("whatsapp:outbox:" + ",".join(ids))[:500] if ids else None
