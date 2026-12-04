"""Extension points. Package 2 receives webhooks and stores the raw fact (a message,
a payment); later packages register handlers here to add their logic. Handlers run
inside the webhook's database transaction: if one raises, the whole webhook is rolled
back and the provider will retry it.

    from app.core import hooks

    @hooks.on_inbound_message
    def handle(db, message, inbound): ...        # package 4 (agent router)

    @hooks.on_payment_event
    def handle(db, event, payment): ...          # package 3; payment is None unless status == "succeeded"

    @hooks.on_voice_result
    def handle(db, result): ...                  # package 5; result is the webhook dict
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

inbound_message_handlers: list[Callable[..., Any]] = []
payment_event_handlers: list[Callable[..., Any]] = []
voice_result_handlers: list[Callable[..., Any]] = []


def on_inbound_message(fn: Callable[..., Any]) -> Callable[..., Any]:
    inbound_message_handlers.append(fn)
    return fn


def on_payment_event(fn: Callable[..., Any]) -> Callable[..., Any]:
    payment_event_handlers.append(fn)
    return fn


def on_voice_result(fn: Callable[..., Any]) -> Callable[..., Any]:
    voice_result_handlers.append(fn)
    return fn


def clear() -> None:
    """Tests only."""
    inbound_message_handlers.clear()
    payment_event_handlers.clear()
    voice_result_handlers.clear()
