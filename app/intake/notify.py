"""Messages of the e-mail intake to the committee and to the company owner (package 10).
Everything goes through app.core.messaging, as proactive messages: they wait for the sending
window like any reminder. Nothing here is an emergency and nothing goes to residents."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.agent import handoff
from app.billing import common
from app.core import messaging
from app.core.config import get_settings
from app.core.models import Building, Outbox
from app.core.timeutil import local_today

T_COMMITTEE_NOTICE = "committee_building_notice"


def signature() -> str:
    return f"{get_settings().BRAND_NAME}, בשם נציגות הבניין (הודעה אוטומטית)"


def to_committee(db: Session, building_id: int, text: str) -> list[Outbox]:
    """One informative message to the committee members who may approve (all of them when
    nobody may). Template committee_building_notice: essential by its name."""
    building = db.get(Building, building_id)
    people = common.committee_people(db, building_id, approvers=True) or common.committee_people(db, building_id)
    rows = []
    for person in people:
        if not person.phone_e164:
            continue
        full = f"שלום {person.full_name},\nעדכון על הבניין ב{building.address}: {text}\nהפרטים בלוח הבקרה.\n{signature()}"
        rows.append(messaging.send_template(
            db, person.phone_e164, T_COMMITTEE_NOTICE,
            {"recipient_name": person.full_name, "building_address": building.address, "notice_text": text[:700],
             "brand_name": get_settings().BRAND_NAME, "text": full},
            building_id=building_id, essential=True))
    return rows


def to_owner(db: Session, kind: str, text: str, *, building_id: int, detail: dict | None = None,
             dedupe_key: str | None = None) -> int:
    building = db.get(Building, building_id)
    return handoff.alert_owner(db, kind, f"{building.address}: {text}", building_id=building_id, detail=detail,
                               dedupe_key=dedupe_key)


def both(db: Session, building_id: int, kind: str, text: str, *, dedupe_key: str, detail: dict | None = None) -> None:
    """Committee and owner, once per dedupe_key."""
    from app.core import scheduler

    if scheduler.claim_in_session(db, "intake_notice", f"intake_notice:{building_id}:{dedupe_key}"):
        to_committee(db, building_id, text)
    to_owner(db, kind, text, building_id=building_id, detail=detail, dedupe_key=f"{kind}:{building_id}:{dedupe_key}")


def waiting_mail(db: Session, building_id: int, reason: str) -> None:
    """A message is waiting in the queue. At most one such alert per building per day."""
    text = f"הגיעה הודעת דוא\"ל שממתינה לבדיקה בתור הדואר של הבניין. הסיבה: {reason}"
    both(db, building_id, "mail_waiting", text, dedupe_key=f"waiting:{local_today().isoformat()}")
