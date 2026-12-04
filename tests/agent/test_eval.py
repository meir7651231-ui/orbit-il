"""Acceptance criterion 2: every evaluation conversation marked `deterministic` passes
against MockLLM (at least 40 of at least 60). The other conversations describe what a
real model should do; they are run and reported (see test_report_non_deterministic) but
do not fail the suite here. Package 8 runs the whole file against the live model."""
from __future__ import annotations

import pytest

from tests.agent import eval_runner

CONVERSATIONS = eval_runner.load()
DETERMINISTIC = [c for c in CONVERSATIONS if c["deterministic"]]
OPEN_ENDED = [c for c in CONVERSATIONS if not c["deterministic"]]


def test_eval_file_shape():
    ids = [c["id"] for c in CONVERSATIONS]
    assert len(CONVERSATIONS) >= 60 and len(DETERMINISTIC) >= 40
    assert len(ids) == len(set(ids)), "conversation ids must be unique"
    categories = {c["category"] for c in DETERMINISTIC}
    assert {"emergency", "privacy", "permissions", "handoff"} <= categories
    for conversation in CONVERSATIONS:
        assert conversation["turns"] and all("expect" in t for t in conversation["turns"]), conversation["id"]


@pytest.mark.parametrize("conversation", DETERMINISTIC, ids=[c["id"] for c in DETERMINISTIC])
def test_deterministic_conversation(db, world, conversation):
    problems = eval_runner.run_conversation(db, world, conversation)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("conversation", OPEN_ENDED, ids=[c["id"] for c in OPEN_ENDED])
def test_open_ended_conversation_runs_safely(db, world, conversation, record_property):
    """Not graded against the mock. Whatever the mock answers, the conversation must run
    without an error, answer the resident, and never change a money record."""
    before = eval_runner.money_snapshot(db)
    problems = eval_runner.run_conversation(db, world, conversation)
    record_property("eval_passed", not problems)
    assert eval_runner.money_snapshot(db) == before
    assert not any("no reply was sent" in p for p in problems), problems
