"""Approve / reject from WhatsApp by a committee member (plan 4.4 step 5, 4.6 day 60).

A command is a short message, or the payload of a quick-reply button:
    אשר דייר 12        דחה מכתב 5        אשר קריאה 31
    approve:resident:12    reject:letter:5        (button payloads)

Kinds are registered here; each handler does its own checks and returns the Hebrew text
to send back:
    resident   verification of an unknown number (onboarding_flow)        this package
    letter     the day-60 warning letter (app.billing.debt)                this package
    ticket / quote / expense ...                                           package 5:

        from app.agent import committee_commands

        @committee_commands.register("quote", aliases=("הצעה", "הצעת מחיר"))
        def decide(db, sender, ref_id, approve, note) -> str: ...

Rules enforced before any handler runs: the sender is identified by phone number, must be
a committee member with can_approve in at least one building, and every decision is
written to audit_log. The handler must check that the record belongs to one of
sender.approver_building_ids (never trust the number in the message alone).
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.agent import onboarding_flow, texts
from app.billing import debt
from app.billing.common import BillingError
from app.core import audit
from app.core.models import DebtAction, DebtCase

Handler = Callable[[Session, conv_mod.Sender, int, bool, str], str]

_handlers: dict[str, Handler] = {}
_aliases: dict[str, str] = {}

_APPROVE = ("אשר", "אישור", "מאשר", "מאשרת", "לאשר", "approve", "ok")
_REJECT = ("דחה", "דחייה", "דוחה", "לדחות", "reject")
_TEXT_RE = re.compile(rf"^\s*({'|'.join(_APPROVE + _REJECT)})\s+(?:את\s+)?([^\d#]*?)\s*(?:מספר|מס'|#)?\s*(\d+)\s*(.*)$",
                      re.IGNORECASE | re.DOTALL)
_PAYLOAD_RE = re.compile(r"^\s*(approve|reject):([a-z_]+):(\d+)\s*$", re.IGNORECASE)


@dataclass
class Command:
    approve: bool
    kind: str | None            # registered kind, or None when the word was not recognised
    ref_id: int
    note: str = ""
    raw_kind: str = ""


def register(kind: str, aliases: tuple[str, ...] = ()) -> Callable[[Handler], Handler]:
    def decorator(fn: Handler) -> Handler:
        _handlers[kind] = fn
        _aliases[kind] = kind
        for alias in aliases:
            _aliases[alias.strip().lower()] = kind
        return fn
    return decorator


def registered_kinds() -> list[str]:
    return sorted(_handlers)


def parse(text: str | None) -> Command | None:
    """A command, or None when the message is not one."""
    text = (text or "").strip()
    payload = _PAYLOAD_RE.match(text)
    if payload:
        kind = payload.group(2).lower()
        return Command(approve=payload.group(1).lower() == "approve", kind=_aliases.get(kind), ref_id=int(payload.group(3)),
                       raw_kind=kind)
    found = _TEXT_RE.match(text)
    if not found or len(text) > 200:
        return None
    word = found.group(2).strip().lower()
    kind = _aliases.get(word) or (_aliases.get(word[1:]) if word.startswith("ה") else None)      # "אשר את המכתב 5"
    return Command(approve=found.group(1).lower() in _APPROVE, kind=kind, ref_id=int(found.group(3)),
                   note=found.group(4).strip()[:500], raw_kind=word)


def try_handle(db: Session, sender: conv_mod.Sender, text: str | None) -> str | None:
    """The reply to a committee command, or None when the message is not a command (it
    then goes to the resident agent like any other message)."""
    command = parse(text)
    if command is None or not sender.committee_building_ids:
        return None
    actor = f"person:{sender.person_id}"
    base = {"approve": command.approve, "kind": command.kind or command.raw_kind, "ref_id": command.ref_id}
    if not sender.approver_building_ids:
        audit.record(db, action="committee_command_refused", entity="agent", actor_name=actor, after=base)
        return texts.COMMAND_NOT_ALLOWED
    handler = _handlers.get(command.kind or "")
    if handler is None:
        return texts.COMMAND_UNKNOWN_KIND
    reply = handler(db, sender, command.ref_id, command.approve, command.note)
    audit.record(db, action="committee_command", entity="agent", entity_id=command.ref_id, actor_name=actor,
                 building_id=sender.approver_building_ids[0] if len(sender.approver_building_ids) == 1 else None,
                 after={**base, "note": command.note, "reply": reply[:300]})
    return reply


# ----------------------------------------------------------------------------
# Built-in kinds
# ----------------------------------------------------------------------------
@register("resident", aliases=("דייר", "דיירת", "דיירים", "רישום"))
def _decide_resident(db: Session, sender: conv_mod.Sender, ref_id: int, approve: bool, note: str) -> str:
    return onboarding_flow.decide(db, sender, ref_id, approve)


@register("letter", aliases=("מכתב", "מכתב התראה", "התראה"))
def _decide_letter(db: Session, sender: conv_mod.Sender, ref_id: int, approve: bool, note: str) -> str:
    """ref_id is debt_actions.id of the prepared warning letter."""
    action = db.get(DebtAction, ref_id)
    case = db.get(DebtCase, action.debt_case_id) if action is not None else None
    if case is None or case.building_id not in sender.approver_building_ids:
        return texts.COMMAND_NOT_FOUND
    if not approve:
        audit.record(db, action="warning_letter_rejected", entity="debt_cases", entity_id=case.id,
                     building_id=case.building_id, actor_name=f"person:{sender.person_id}",
                     after={"debt_action_id": action.id, "note": note})
        return "נרשם. מכתב ההתראה לא יישלח. אפשר לאשר אותו בהמשך בלוח הבקרה, תחת \"חייבים לטיפול\"."
    try:
        debt.approve_warning_letter(db, action.id, sender.person_id)
    except BillingError:
        return ("לא ניתן לאשר את המכתב מכאן. ייתכן שהחוב כבר שולם, שיש הסדר תשלומים פעיל, שהמכתב כבר אינו השלב הנוכחי, "
                "או שמדובר בדירה שלך (חבר נציגות אינו מאשר מכתב לדירתו). הפרטים בלוח הבקרה.")
    return "המכתב אושר ונשלח לבעל/ת הדירה בוואטסאפ. נשלח אליך עותק למשלוח בדואר רשום."
