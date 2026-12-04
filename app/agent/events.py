"""Extension points between the resident agent (package 4) and dispatch (package 5).

The agent creates the `tickets` row and its first `ticket_events` row, then calls the
handlers registered here. Triage, vendor assignment, quotes, the on-call voice call and
escalation all belong to package 5; nothing of that happens in this package.

    from app.agent import events

    @events.on_ticket_opened
    def handle(db, ticket, info): ...            # a normal / urgent ticket from a conversation

    @events.on_emergency_reported
    def handle(db, ticket, info): ...            # an emergency ticket (urgency=emergency)

    @events.on_ticket_updated
    def handle(db, ticket, event): ...           # a reporter added a note, a photo or a detail

    @events.on_vendor_message
    def handle(db, vendor, conversation, message, inbound) -> bool: ...   # True = handled

    @events.on_resident_message                  # ADDITION (package 5): before the model, after the
    def handle(db, sender, conversation, message, inbound) -> bool: ...   # emergency check and committee
                                                 # commands. True = handled and answered (e.g. the answer
                                                 # to "was the fault fixed?"); the agent then stays silent

    events.set_ticket_status_provider(fn)        # fn(db, ticket_id) -> dict, see docs/wp4-handoff.md
    events.set_schedule_provider(fn)             # fn(db, building_id, trade | None) -> list[dict]

Handlers run inside the transaction of the inbound WhatsApp webhook and must not commit.
A handler that raises does NOT lose the ticket or the reply to the resident: the error is
written to audit_log (action `agent_handler_error`) and the owner is alerted.

`info` (dict): source ("keyword" | "llm" | "tool"), kind (emergency kind or None),
life_threatening (bool), trade (suggested Trade value or None), text (the resident's
words), conversation_id, reporter_person_id, verified_reporter (bool), media_paths (list).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

ticket_opened_handlers: list[Callable[..., Any]] = []
emergency_reported_handlers: list[Callable[..., Any]] = []
ticket_updated_handlers: list[Callable[..., Any]] = []
vendor_message_handlers: list[Callable[..., Any]] = []
resident_message_handlers: list[Callable[..., Any]] = []
_providers: dict[str, Callable[..., Any] | None] = {"ticket_status": None, "schedule": None}


def on_ticket_opened(fn: Callable[..., Any]) -> Callable[..., Any]:
    ticket_opened_handlers.append(fn)
    return fn


def on_emergency_reported(fn: Callable[..., Any]) -> Callable[..., Any]:
    emergency_reported_handlers.append(fn)
    return fn


def on_ticket_updated(fn: Callable[..., Any]) -> Callable[..., Any]:
    ticket_updated_handlers.append(fn)
    return fn


def on_vendor_message(fn: Callable[..., Any]) -> Callable[..., Any]:
    vendor_message_handlers.append(fn)
    return fn


def on_resident_message(fn: Callable[..., Any]) -> Callable[..., Any]:
    resident_message_handlers.append(fn)
    return fn


def set_ticket_status_provider(fn: Callable[..., Any] | None) -> None:
    _providers["ticket_status"] = fn


def set_schedule_provider(fn: Callable[..., Any] | None) -> None:
    _providers["schedule"] = fn


def ticket_status_provider() -> Callable[..., Any] | None:
    return _providers["ticket_status"]


def schedule_provider() -> Callable[..., Any] | None:
    return _providers["schedule"]


def fire(db: Session, handlers: list[Callable[..., Any]], *args: Any, label: str = "") -> list[Any]:
    """Call every handler inside a savepoint. A failing handler is rolled back alone,
    recorded, and reported to the owner; the others still run."""
    from app.agent import handoff

    results = []
    for handler in list(handlers):
        try:
            with db.begin_nested():
                results.append(handler(db, *args))
        except Exception as exc:  # noqa: BLE001 - package 5 code must never break the reply to the resident
            log.exception("agent event handler %s failed", getattr(handler, "__name__", handler))
            handoff.alert_owner(db, "agent_handler_error",
                                f"תקלה פנימית בטיפול באירוע ({label}): {type(exc).__name__}. נדרשת בדיקה ידנית.",
                                detail={"handler": getattr(handler, "__name__", str(handler)), "error": str(exc)[:500]})
    return results


def snapshot() -> tuple:
    """Tests: the current registrations, to restore with restore()."""
    return (list(ticket_opened_handlers), list(emergency_reported_handlers), list(ticket_updated_handlers),
            list(vendor_message_handlers), dict(_providers), list(resident_message_handlers))


def restore(saved: tuple) -> None:
    ticket_opened_handlers[:], emergency_reported_handlers[:], ticket_updated_handlers[:] = saved[0], saved[1], saved[2]
    vendor_message_handlers[:] = saved[3]
    _providers.update(saved[4])
    if len(saved) > 5:
        resident_message_handlers[:] = saved[5]
