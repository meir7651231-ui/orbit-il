"""Transfer to a human (plan 4.3 steps 3 and 5).

A handoff is: conversations.handoff_status = pending, a record in
conversations.state_json["handoff"], a row in audit_log (action `handoff_requested`)
and a WhatsApp alert to the company owner (every active admin user).

Statuses: none -> pending (the agent asked for a human; it keeps answering simple
things) -> taken (a human took the conversation in the dashboard; the agent stays silent
except for emergencies) -> none (resolved). `take`, `reply_as_human` and `resolve` are
for the owner's handoff queue of package 6.

Reasons (state_json["handoff"]["reason"]):
  resident_request   the resident wrote "נציג" / "בן אדם"
  tool               the model called request_human
  guardrail          a reply was blocked (promise, legal advice, privacy)
  unsure             two consecutive replies the model marked as not confident
  abuse              threat or abusive language
  llm_failure        the LLM provider failed
  unverified_sender  an unknown number waiting for the committee
  emergency_unrouted an emergency with no building to open a ticket in
  vendor_message     a vendor wrote and package 5 is not installed
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.agent import texts
from app.billing import common
from app.core import audit, messaging, scheduler
from app.core.models import Building, Conversation, HandoffStatus, Message, MessageDirection, Person
from app.core.phones import format_phone_local
from app.core.timeutil import to_local, utcnow

log = logging.getLogger(__name__)

OWNER_ALERT_TEMPLATE = "owner_alert"

# Who is told to the resident as the one who will come back (plan 4.3: "מי יחזור אליו ומתי").
TOPIC_TARGET = {
    "complaint_neighbor": "committee", "dispute": "committee", "discount_or_plan": "committee",
    "payment_proof": "committee", "special_request": "committee",
    "legal": "owner", "standing_charge": "owner", "abuse": "owner", "other": "owner",
}
TOPIC_HE = {
    "complaint_neighbor": "תלונה על שכן", "dispute": "מחלוקת או סכסוך", "discount_or_plan": "בקשת הנחה, זיכוי או הסדר תשלומים",
    "payment_proof": "אסמכתה לתשלום שלא נרשם", "special_request": "בקשה חריגה", "legal": "שאלה משפטית",
    "standing_charge": "חיוב חודשי קבוע", "abuse": "שפה פוגענית או איום", "other": "פנייה כללית",
}
REASON_HE = {
    "resident_request": "הדייר ביקש נציג", "tool": "העוזר האוטומטי העביר את הפנייה", "guardrail": "תשובה נחסמה בבקרה",
    "unsure": "שתי תשובות לא בטוחות ברצף", "abuse": "שפה פוגענית או איום", "llm_failure": "תקלה במענה האוטומטי",
    "unverified_sender": "מספר לא מוכר ממתין לאימות", "emergency_unrouted": "דיווח חירום בלי בניין מזוהה",
    "vendor_message": "הודעה מבעל מקצוע",
}


def owner_people(db: Session) -> list[Person]:
    return [p for p in common.admin_people(db) if p.phone_e164]


def owner_phone(db: Session) -> str | None:
    people = owner_people(db)
    return people[0].phone_e164 if people else None


def alert_owner(db: Session, kind: str, text: str, *, building_id: int | None = None, detail: dict | None = None,
                emergency: bool = False, dedupe_key: str | None = None) -> int:
    """Tell the company owner about something that needs a person. Always written to
    audit_log; the WhatsApp alert is skipped when `dedupe_key` was already used.
    Returns how many alerts were queued."""
    audit.record(db, action=kind, entity="agent", building_id=building_id, actor_name="agent",
                 after={"text": text[:1000], **(detail or {})})
    if dedupe_key and not scheduler.claim_in_session(db, "agent_alert", f"agent_alert:{dedupe_key}"):
        return 0
    sent = 0
    for person in owner_people(db):
        messaging.send_template(db, person.phone_e164, OWNER_ALERT_TEMPLATE,
                                {"alert": text[:900], "kind": kind, "text": f"התראה למנהל ({texts.brand()}): {text}"},
                                building_id=building_id, emergency=emergency, essential=True)
        sent += 1
    return sent


def _summary_line(db: Session, conversation: Conversation, sender: conv_mod.Sender) -> str:
    who = sender.person.full_name if sender.person else "מספר לא מוכר"
    building = db.get(Building, conversation.building_id) if conversation.building_id else None
    where = f", {building.address}" if building else ""
    units = f", דירה {', '.join(sender.unit_numbers)}" if sender.unit_numbers else ""
    return f"{who} ({format_phone_local(sender.phone)}{where}{units})"


def request(db: Session, conversation: Conversation, sender: conv_mod.Sender, *, reason: str, topic: str = "other",
            summary: str = "", notify: bool = True) -> dict:
    """Open (or add to) a handoff for this conversation. Returns the handoff record;
    record["target"] is "committee" or "owner": who the resident is told will answer."""
    now = utcnow()
    topic = topic if topic in TOPIC_TARGET else "other"
    state = conv_mod.get_state(conversation)
    record = dict(state.get("handoff") or {})
    already_open = conversation.handoff_status != HandoffStatus.NONE and bool(record)
    entry = {"at": now.isoformat(), "reason": reason, "topic": topic, "summary": summary[:1000]}
    if already_open:
        record.setdefault("items", []).append(entry)
    else:
        record = {"opened_at": now.isoformat(), "reason": reason, "topic": topic, "summary": summary[:1000],
                  "target": TOPIC_TARGET[topic], "items": [entry]}
        conversation.handoff_status = HandoffStatus.PENDING
    record["already_open"] = already_open
    conv_mod.set_state(conversation, handoff=record, unsure_streak=None)
    audit.record(db, action="handoff_requested", entity="conversations", entity_id=conversation.id,
                 building_id=conversation.building_id,
                 actor_name=f"person:{sender.person_id}" if sender.person_id else "agent",
                 after={"reason": reason, "topic": topic, "summary": summary[:1000], "target": record["target"],
                        "added_to_open_handoff": already_open})
    if notify and not already_open:
        text = (f"פנייה ממתינה לטיפול אנושי. {_summary_line(db, conversation, sender)}. "
                f"סיבה: {REASON_HE.get(reason, reason)}; נושא: {TOPIC_HE.get(topic, topic)}."
                + (f" תוכן: {summary[:300]}" if summary else ""))
        alert_owner(db, "handoff_alert", text, building_id=conversation.building_id,
                    detail={"conversation_id": conversation.id, "reason": reason, "topic": topic})
    return record


def note_unsure(db: Session, conversation: Conversation, sender: conv_mod.Sender, last_text: str) -> bool:
    """Count a not-confident reply. On the second in a row a handoff is opened
    (plan 4.3 step 5). Returns True when it was."""
    streak = int(conv_mod.get_state(conversation).get("unsure_streak", 0)) + 1
    if streak >= 2:
        request(db, conversation, sender, reason="unsure", summary=last_text)
        return True
    conv_mod.set_state(conversation, unsure_streak=streak)
    return False


def note_confident(conversation: Conversation) -> None:
    if conv_mod.get_state(conversation).get("unsure_streak"):
        conv_mod.set_state(conversation, unsure_streak=None)


# ----------------------------------------------------------------------------
# For the owner's handoff queue (package 6)
# ----------------------------------------------------------------------------
def pending(db: Session, building_id: int | None = None) -> list[dict]:
    """Open handoffs, oldest first: conversation id, status, person, phone, record."""
    stmt = select(Conversation).where(Conversation.handoff_status != HandoffStatus.NONE).order_by(Conversation.id)
    if building_id is not None:
        stmt = stmt.where(Conversation.building_id == building_id)
    out = []
    for conversation in db.scalars(stmt):
        record = (conversation.state_json or {}).get("handoff") or {}
        person = db.get(Person, conversation.person_id) if conversation.person_id else None
        out.append({"conversation_id": conversation.id, "status": conversation.handoff_status.value,
                    "building_id": conversation.building_id, "person_id": conversation.person_id,
                    "person_name": person.full_name if person else None, "phone": conversation.phone_e164,
                    "opened_at": record.get("opened_at"), "reason": record.get("reason"), "topic": record.get("topic"),
                    "target": record.get("target"), "summary": record.get("summary"), "items": record.get("items", [])})
    out.sort(key=lambda row: row["opened_at"] or "")
    return out


def take(db: Session, conversation_id: int, by_person_id: int) -> Conversation:
    """A human takes the conversation: from now on the agent does not answer in it
    (emergencies excepted) until resolve()."""
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise ValueError("conversation not found")
    conversation.handoff_status = HandoffStatus.TAKEN
    record = dict(conv_mod.get_state(conversation).get("handoff") or {})
    record.update({"taken_at": utcnow().isoformat(), "taken_by_person_id": by_person_id})
    conv_mod.set_state(conversation, handoff=record)
    audit.record(db, action="handoff_taken", entity="conversations", entity_id=conversation.id,
                 building_id=conversation.building_id, actor_name=f"person:{by_person_id}")
    return conversation


def reply_as_human(db: Session, conversation_id: int, by_person_id: int, text: str) -> Message:
    """A human answer inside the conversation. Sent as written, with no automatic-assistant
    line, and logged in `messages`. The caller must check that the WhatsApp 24-hour window
    is still open (conversation.last_inbound_at); outside it only a template can be sent."""
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or not conversation.phone_e164:
        raise ValueError("conversation not found")
    if conversation.handoff_status != HandoffStatus.TAKEN:
        take(db, conversation_id, by_person_id)
    outbox = messaging.send_text(db, conversation.phone_e164, text, proactive=False,
                                 building_id=conversation.building_id)
    message = Message(conversation_id=conversation.id, direction=MessageDirection.OUT, body=text,
                      provider_message_id=outbox.provider_message_id, sent_at=utcnow(),
                      delivery_status=outbox.status.value)
    db.add(message)
    audit.record(db, action="handoff_reply", entity="conversations", entity_id=conversation.id,
                 building_id=conversation.building_id, actor_name=f"person:{by_person_id}",
                 after={"text": text[:1000]})
    db.flush()
    return message


def resolve(db: Session, conversation_id: int, by_person_id: int, note: str = "") -> Conversation:
    """Close the handoff; the agent answers again."""
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise ValueError("conversation not found")
    record = conv_mod.get_state(conversation).get("handoff") or {}
    conversation.handoff_status = HandoffStatus.NONE
    conv_mod.set_state(conversation, handoff=None, unsure_streak=None)
    audit.record(db, action="handoff_resolved", entity="conversations", entity_id=conversation.id,
                 building_id=conversation.building_id, actor_name=f"person:{by_person_id}",
                 before=record, after={"note": note[:1000], "resolved_at": to_local(utcnow()).isoformat()})
    return conversation
