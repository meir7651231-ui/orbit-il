"""Conversation plumbing shared by the agent modules: who the sender is, the state kept
in conversations.state_json, the history given to the model, and the one function that
sends a reply (so the "automatic assistant" line and the message log are never skipped).

Identity is decided here and only here, from the phone number the provider reports
(plan chapter 6, obstacle 7). Nothing a person writes changes who they are.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import texts
from app.billing import service as billing
from app.core import audit, messaging
from app.core.config import get_settings
from app.core.models import (
    CommitteeMember,
    Conversation,
    Message,
    MessageDirection,
    Outbox,
    Person,
    User,
    UserRole,
    Vendor,
)
from app.core.timeutil import ensure_utc, utcnow

RESIDENT = "resident"
COMMITTEE = "committee"
VENDOR = "vendor"
ADMIN = "admin"
UNKNOWN = "unknown"

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif", ".bmp"}
AUDIO_SUFFIXES = {".ogg", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".amr"}


@dataclass
class Sender:
    """Who wrote, resolved from the phone number alone."""
    kind: str
    phone: str
    person: Person | None = None
    units: list[dict] = field(default_factory=list)          # billing.units_of_person rows
    committee_building_ids: list[int] = field(default_factory=list)
    approver_building_ids: list[int] = field(default_factory=list)
    vendor: Vendor | None = None
    is_admin: bool = False

    @property
    def person_id(self) -> int | None:
        return self.person.id if self.person else None

    @property
    def building_ids(self) -> list[int]:
        ids = {u["building_id"] for u in self.units} | set(self.committee_building_ids)
        return sorted(ids)

    @property
    def building_id(self) -> int | None:
        """The building, when there is exactly one."""
        ids = self.building_ids
        return ids[0] if len(ids) == 1 else None

    @property
    def unit_numbers(self) -> list[str]:
        return [u["unit_number"] for u in self.units]

    @property
    def is_resident(self) -> bool:
        return bool(self.units)


def identify(db: Session, phone: str) -> Sender:
    person = db.scalar(select(Person).where(Person.phone_e164 == phone))
    vendor = db.scalars(select(Vendor).where(Vendor.phone_e164 == phone, Vendor.active.is_(True)).order_by(Vendor.id)).first()
    if person is None:
        return Sender(kind=VENDOR if vendor else UNKNOWN, phone=phone, vendor=vendor)
    units = billing.units_of_person(db, person.id)
    memberships = db.scalars(select(CommitteeMember).where(CommitteeMember.person_id == person.id)).all()
    committee_ids = [m.building_id for m in memberships]
    approver_ids = [m.building_id for m in memberships if m.can_approve]
    is_admin = db.scalar(select(User.id).where(User.person_id == person.id, User.role == UserRole.ADMIN,
                                               User.active.is_(True))) is not None
    if units:
        kind = RESIDENT
    elif committee_ids:
        kind = COMMITTEE
    elif vendor is not None:
        kind = VENDOR
    elif is_admin:
        kind = ADMIN
    else:
        kind = UNKNOWN
    return Sender(kind=kind, phone=phone, person=person, units=units, committee_building_ids=committee_ids,
                  approver_building_ids=approver_ids, vendor=vendor, is_admin=is_admin)


# ----------------------------------------------------------------------------
# State (conversations.state_json)
# ----------------------------------------------------------------------------
def get_state(conversation: Conversation) -> dict:
    return dict(conversation.state_json or {})


def set_state(conversation: Conversation, **changes) -> dict:
    """Merge changes into state_json (a value of None removes the key)."""
    state = get_state(conversation)
    for key, value in changes.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    conversation.state_json = state        # a new dict, so SQLAlchemy sees the change
    return state


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def within(value: str | None, minutes: int, now: datetime | None = None) -> bool:
    moment = parse_time(value)
    return moment is not None and (now or utcnow()) - moment <= timedelta(minutes=minutes)


# ----------------------------------------------------------------------------
# Media
# ----------------------------------------------------------------------------
def media_kind(path: str | None) -> str | None:
    """'image', 'audio', 'file' or None."""
    if not path:
        return None
    suffix = PurePosixPath(path.replace("\\", "/")).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    return "file"


PENDING_MEDIA_MINUTES = 30


def remember_media(conversation: Conversation, path: str) -> None:
    pending = [m for m in get_state(conversation).get("pending_media", []) if within(m.get("at"), PENDING_MEDIA_MINUTES)]
    pending.append({"path": path, "at": utcnow().isoformat()})
    set_state(conversation, pending_media=pending[-5:])


def take_pending_media(conversation: Conversation) -> list[str]:
    """Media the person sent recently that is not attached to a ticket yet; clears the list."""
    pending = [m["path"] for m in get_state(conversation).get("pending_media", [])
               if within(m.get("at"), PENDING_MEDIA_MINUTES)]
    set_state(conversation, pending_media=None)
    return pending


# ----------------------------------------------------------------------------
# History for the model
# ----------------------------------------------------------------------------
def user_content(text: str, media_path: str | None) -> str:
    kind = media_kind(media_path)
    if kind == "image":
        return (text + "\n" if text else "") + "[הדייר צירף תמונה להודעה]"
    if kind is not None:
        return (text + "\n" if text else "") + "[הדייר צירף קובץ להודעה]"
    return text


def build_history(db: Session, conversation: Conversation, current: Message) -> list[dict]:
    """The last messages of the current session as Anthropic-style history, ending with
    the current inbound message. Only message texts: no account data is added here."""
    settings = get_settings()
    since = utcnow() - timedelta(hours=settings.AGENT_SESSION_GAP_HOURS)
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conversation.id, Message.id < current.id,
                              Message.sent_at >= since)
        .order_by(Message.id.desc()).limit(settings.AGENT_HISTORY_MESSAGES)).all()
    history: list[dict] = []
    for row in reversed(rows):
        role = "user" if row.direction == MessageDirection.IN else "assistant"
        body = user_content(row.body or "", row.media_path) if role == "user" else (row.body or "")
        if not body:
            continue
        if history and history[-1]["role"] == role:
            history[-1]["content"] += "\n" + body
        else:
            history.append({"role": role, "content": body})
    while history and history[0]["role"] != "user":
        history.pop(0)
    current_body = user_content(current.body or "", current.media_path)
    if history and history[-1]["role"] == "user":
        history[-1]["content"] += "\n" + current_body
    else:
        history.append({"role": "user", "content": current_body})
    return history


# ----------------------------------------------------------------------------
# Sending
# ----------------------------------------------------------------------------
def is_new_session(db: Session, conversation: Conversation) -> bool:
    """True when this conversation has no outgoing message in the last
    AGENT_SESSION_GAP_HOURS: the next reply is "the first message of a conversation"."""
    last = db.scalar(select(Message.sent_at).where(Message.conversation_id == conversation.id,
                                                   Message.direction == MessageDirection.OUT)
                     .order_by(Message.id.desc()).limit(1))
    if last is None:
        return True
    return utcnow() - ensure_utc(last) > timedelta(hours=get_settings().AGENT_SESSION_GAP_HOURS)


def has_any_outgoing(db: Session, conversation: Conversation) -> bool:
    return db.scalar(select(Message.id).where(Message.conversation_id == conversation.id,
                                              Message.direction == MessageDirection.OUT).limit(1)) is not None


def identified(text: str, *, first_of_session: bool, emergency: bool = False, first_ever: bool = False) -> str:
    """Add the "automatic assistant" identification to the first reply of a session
    (plan 4.3: the agent always identifies itself as an automatic assistant). In an
    emergency the phone numbers stay on the first line and the identification goes last."""
    if not first_of_session:
        return text
    if texts.AUTOMATED_MARKER not in text:
        text = f"{text}\n{texts.automated_suffix()}" if emergency else f"{texts.intro_line()}\n{text}"
    if first_ever and not emergency and get_settings().PRIVACY_NOTICE_URL not in text:
        text = f"{text}\n\n{texts.privacy_line()}"
    return text


def reply(db: Session, conversation: Conversation, phone: str, text: str, *, emergency: bool = False,
          tool_calls: list | None = None, building_id: int | None = None) -> Message:
    """Send a reply inside the conversation and log it in `messages`. The only way the
    agent talks to the person who wrote."""
    first = is_new_session(db, conversation)
    body = identified(text, first_of_session=first, emergency=emergency,
                      first_ever=first and not has_any_outgoing(db, conversation))
    outbox: Outbox = messaging.send_text(db, phone, body, proactive=False, emergency=emergency,
                                         building_id=building_id or conversation.building_id)
    message = Message(conversation_id=conversation.id, direction=MessageDirection.OUT, body=body,
                      provider_message_id=outbox.provider_message_id, llm_tool_calls_json=tool_calls or None,
                      sent_at=utcnow(), delivery_status=outbox.status.value)
    db.add(message)
    db.flush()
    return message


def log_decision(db: Session, conversation: Conversation, action: str, detail: dict | None = None,
                 actor: str | None = None) -> None:
    """Every routing decision goes to audit_log (plan 4.3 step 4)."""
    audit.record(db, action=action, entity="conversations", entity_id=conversation.id,
                 building_id=conversation.building_id, actor_name=actor or "agent", after=detail or {})
