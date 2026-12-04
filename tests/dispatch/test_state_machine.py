"""Criterion 1: every allowed move of the ticket state machine works, and every other
move is refused (for example new -> closed)."""
from __future__ import annotations

import itertools

import pytest

from app.core import models as m
from app.dispatch import tickets

S = m.TicketStatus
ALL = list(S)
ALLOWED_PAIRS = [(a, b) for a, targets in tickets.ALLOWED.items() for b in targets]
FORBIDDEN_PAIRS = [(a, b) for a, b in itertools.product(ALL, ALL)
                   if a != S.ESCALATED and b not in tickets.ALLOWED[a]]


def _ticket(db, world, status) -> m.Ticket:
    ticket = m.Ticket(building_id=world.building.id, category="plumbing", description="נזילה", location="לובי", status=status)
    db.add(ticket)
    db.flush()
    return ticket


def test_the_table_covers_every_status_and_the_plan_path_exists():
    assert set(tickets.ALLOWED) == set(S)
    path = [S.NEW, S.TRIAGED, S.AWAITING_QUOTES, S.AWAITING_APPROVAL, S.ASSIGNED, S.SCHEDULED, S.IN_PROGRESS,
            S.DONE_BY_VENDOR, S.VERIFIED, S.CLOSED]                      # plan 4.4, in order
    assert all((a, b) in ALLOWED_PAIRS for a, b in itertools.pairwise(path))
    assert tickets.ALLOWED[S.CLOSED] == frozenset() and tickets.ALLOWED[S.CANCELLED] == frozenset()
    assert len(ALLOWED_PAIRS) + len(FORBIDDEN_PAIRS) == len(ALL) * (len(ALL) - 1)


@pytest.mark.parametrize("before,after", ALLOWED_PAIRS, ids=lambda s: s.value)
def test_allowed_transition(db, world, before, after):
    ticket = _ticket(db, world, before)
    tickets.transition(db, ticket, after)
    assert ticket.status == after
    event = tickets.last_event(db, ticket.id, after.value)
    assert event is not None and event.data_json["from"] == before.value
    assert (ticket.closed_at is not None) == (after in (S.CLOSED, S.CANCELLED))


@pytest.mark.parametrize("before,after", FORBIDDEN_PAIRS, ids=lambda s: s.value)
def test_forbidden_transition_is_refused_and_writes_nothing(db, world, before, after):
    ticket = _ticket(db, world, before)
    with pytest.raises(tickets.TransitionError):
        tickets.transition(db, ticket, after)
    assert ticket.status == before and tickets.events_of(db, ticket.id) == []
    assert tickets.move(db, ticket, after) is False


def test_new_to_closed_is_refused(db, world):
    ticket = _ticket(db, world, S.NEW)
    with pytest.raises(tickets.TransitionError, match="new -> closed"):
        tickets.transition(db, ticket, S.CLOSED)


@pytest.mark.parametrize("before", [s for s in ALL if s not in (S.CLOSED, S.CANCELLED, S.ESCALATED)], ids=lambda s: s.value)
def test_escalated_keeps_the_stage_and_continues_from_it(db, world, before):
    """From `escalated` a ticket may go back to the stage it came from, or to anything that
    stage allows; nothing else."""
    for after in ALL:
        ticket = _ticket(db, world, before)
        assert tickets.escalate(db, ticket, "sla") is True
        assert ticket.status == S.ESCALATED and tickets.stage(db, ticket) == before
        allowed = after != S.ESCALATED and (after == before or after in tickets.ALLOWED[before])
        assert tickets.can_transition(db, ticket, after) is allowed
        if allowed:
            tickets.transition(db, ticket, after)
            assert ticket.status == after
        else:
            with pytest.raises(tickets.TransitionError):
                tickets.transition(db, ticket, after)


def test_final_statuses_cannot_be_escalated_or_reopened(db, world):
    for final in (S.CLOSED, S.CANCELLED):
        ticket = _ticket(db, world, final)
        assert tickets.escalate(db, ticket, "sla") is False
        for after in ALL:
            assert tickets.can_transition(db, ticket, after) is False
