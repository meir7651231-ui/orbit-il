"""Shared fixtures. Everything runs against a temporary SQLite file and temporary
var/ and files/ directories, with mock providers and no network."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="bm-tests-"))
os.environ.update({
    "APP_ENV": "test",
    "PROVIDER_MODE": "mock",
    # TEST_DATABASE_URL lets the suite run against PostgreSQL as well (optional).
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_TMP / 'test.db'}",
    "VAR_DIR": str(_TMP / "var"),
    "FILES_DIR": str(_TMP / "files"),
    "SCHEDULER_ENABLED": "false",
    "SECRET_KEY": "test-secret-key",
    "BASE_URL": "http://testserver",
    "WHATSAPP_APP_SECRET": "",
    "PAYMENTS_WEBHOOK_SECRET": "",
    "VOICE_WEBHOOK_SECRET": "",
})

import pytest
from fastapi.testclient import TestClient

from app.adapters import factory
from app.core import auth, hooks, timeutil
from app.core import models as m
from app.core.config import reset_settings_cache
from app.core.db import create_all, drop_all, new_session

# Importing the application loads every extension module (EXTENSION_MODULES), so the hooks
# that later packages register at import time exist before the first test saves the hook lists.
from app.main import app as _app  # noqa: F401, I001

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def tmp_root() -> Path:
    return _TMP


_schema_built_for: list[str] = []


def reset_database() -> None:
    """An empty database for the next test. SPEED (package 8, docs/changes.md): the schema is
    created once per engine and the ROWS are removed between tests (ids start from 1 again),
    instead of dropping and re-creating some 35 tables a thousand times. The result for a test is
    the same; whenever the fast path cannot be trusted (another engine, a test that dropped or
    altered tables) the old drop_all + create_all runs."""
    from sqlalchemy import inspect, text

    from app.core.db import Base, get_engine

    engine = get_engine()
    tables = [t.name for t in Base.metadata.sorted_tables]
    try:
        if _schema_built_for != [str(engine.url)] or set(inspect(engine).get_table_names()) != set(tables):
            raise LookupError("schema not built by this fixture")
        if engine.dialect.name == "sqlite":
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
                try:
                    conn.exec_driver_sql("BEGIN")
                    for name in tables:
                        conn.exec_driver_sql(f'DELETE FROM "{name}"')
                    if conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").first():
                        conn.exec_driver_sql("DELETE FROM sqlite_sequence")
                    conn.exec_driver_sql("COMMIT")
                finally:
                    conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        else:
            with engine.begin() as conn:
                conn.execute(text("TRUNCATE TABLE " + ", ".join(f'"{name}"' for name in tables) + " RESTART IDENTITY CASCADE"))
    except Exception:  # noqa: BLE001 - anything unexpected: the slow, certain way
        drop_all()
        create_all()
        _schema_built_for[:] = [str(engine.url)]


@pytest.fixture(autouse=True)
def clean_state():
    """An empty database and fresh mock providers for every test."""
    reset_settings_cache()
    reset_database()
    factory.reset()
    auth.auth_limiter.reset()             # the /auth rate limit is per process (package 6)
    saved_hooks = (list(hooks.inbound_message_handlers), list(hooks.payment_event_handlers),
                   list(hooks.voice_result_handlers))
    from app.agent import events as agent_events

    saved_agent_events = agent_events.snapshot()
    for name in ("outbox.jsonl", "mock_payments.json", "mock_invoices.json", "voice_calls.jsonl"):
        (_TMP / "var" / name).unlink(missing_ok=True)
    yield
    timeutil.set_clock(None)
    hooks.inbound_message_handlers[:], hooks.payment_event_handlers[:], hooks.voice_result_handlers[:] = saved_hooks
    agent_events.restore(saved_agent_events)
    factory.reset()


@pytest.fixture
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def client():
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def fresh(session) -> None:
    """Make a test session see what other sessions (the app) committed."""
    session.rollback()
    session.expire_all()


# ---- data builders -------------------------------------------------------------
_phone_counter = [0]


def make_phone() -> str:
    _phone_counter[0] += 1
    return f"+97250{_phone_counter[0]:07d}"


def make_building(db, name: str = "בניין בדיקה", units: int = 3, **kwargs) -> m.Building:
    building = m.Building(name=name, address=f"{name} 1", city="תל אביב", units_count=units,
                          status=m.BuildingStatus.ACTIVE, bank_name="בנק", bank_branch="1", bank_account="123",
                          gush="100", helka="5", **kwargs)
    db.add(building)
    db.flush()
    for number in range(1, units + 1):
        unit = m.Unit(building_id=building.id, number=str(number), floor=1, area_sqm=80.0, monthly_fee_agorot=35_000)
        db.add(unit)
        db.flush()
        owner = m.Person(full_name=f"בעלים {name} {number}", phone_e164=make_phone())
        db.add(owner)
        db.flush()
        db.add(m.UnitPerson(unit_id=unit.id, person_id=owner.id, role=m.UnitRole.OWNER, is_payer=True))
    db.flush()
    return building


def make_user(db, role: str, building: m.Building | None = None, name: str = "משתמש") -> m.User:
    person = m.Person(full_name=name, phone_e164=make_phone())
    db.add(person)
    db.flush()
    if role == "committee" and building is not None:
        db.add(m.CommitteeMember(building_id=building.id, person_id=person.id, role=m.CommitteeRole.CHAIR,
                                 can_approve=True, is_bank_signatory=True))
    if role == "owner_viewer" and building is not None:
        unit = db.query(m.Unit).filter_by(building_id=building.id).first()
        db.add(m.UnitPerson(unit_id=unit.id, person_id=person.id, role=m.UnitRole.OWNER, is_payer=False))
    user = m.User(person_id=person.id, role=role)
    db.add(user)
    db.flush()
    return user


def auth_headers(user: m.User) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth.create_session_token(user.id)}"}


@pytest.fixture
def two_buildings(db):
    """Building A and building B, a committee user for each, and an admin."""
    a = make_building(db, "אלף")
    b = make_building(db, "בית")
    users = {"committee_a": make_user(db, "committee", a, "ועד א"), "committee_b": make_user(db, "committee", b, "ועד ב"),
             "admin": make_user(db, "admin", None, "מנהל"), "owner_a": make_user(db, "owner_viewer", a, "בעלים א")}
    db.commit()
    return {"a": a, "b": b, **users}
