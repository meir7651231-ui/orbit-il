"""Audit log.

Two ways rows get into audit_log:

1. Automatically: every INSERT / UPDATE / DELETE done through the ORM on a model
   marked __audited__ = True (all money and legal records, see models.FINANCIAL_MODELS)
   writes a row in the same transaction. Nothing has to be called. If the business
   transaction rolls back, so does the audit row.
2. Explicitly: audit.record(db, action=..., entity=..., ...) for events that are not a
   row change (login, export, approval click, viewing a debtor list).

The acting party: the auth dependency stores it on the request's session
(audit.bind_actor(db, "person:5")), so every change in an authenticated request is
attributed. Jobs and scripts use `with audit.actor("person:5"):` (a context variable);
the default is "system".

Limit: bulk statements (session.execute(update(...))) bypass the ORM and are NOT
audited. Money records must be changed through ORM objects.
"""
from __future__ import annotations

import enum
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import event, insert, inspect
from sqlalchemy.orm import Session

from app.core.models import AuditLog
from app.core.timeutil import utcnow

_actor: ContextVar[str] = ContextVar("audit_actor", default="system")
_ip: ContextVar[str | None] = ContextVar("audit_ip", default=None)

MASK = "***"


def set_actor(actor: str, ip: str | None = None) -> None:
    _actor.set(actor)
    _ip.set(ip)


def bind_actor(db: Session, actor_name: str, ip: str | None = None) -> None:
    """Attribute everything done through this session to actor_name."""
    db.info["audit_actor"] = actor_name
    db.info["audit_ip"] = ip


def current_actor(db: Session | None = None) -> str:
    if db is not None and db.info.get("audit_actor"):
        return db.info["audit_actor"]
    return _actor.get()


def _current_ip(db: Session | None = None) -> str | None:
    if db is not None and db.info.get("audit_ip"):
        return db.info["audit_ip"]
    return _ip.get()


@contextmanager
def actor(name: str, ip: str | None = None) -> Iterator[None]:
    t1, t2 = _actor.set(name), _ip.set(ip)
    try:
        yield
    finally:
        _actor.reset(t1)
        _ip.reset(t2)


def _jsonable(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value


def snapshot(obj: Any) -> dict:
    """Column values of an ORM object as a JSON-safe dict (masked columns hidden)."""
    masked = getattr(obj, "__audit_masked__", ())
    out = {}
    for col in inspect(obj).mapper.column_attrs:
        value = getattr(obj, col.key)
        out[col.key] = MASK if (col.key in masked and value is not None) else _jsonable(value)
    return out


def record(db: Session, *, action: str, entity: str, entity_id: int | None = None,
           before: dict | None = None, after: dict | None = None, building_id: int | None = None,
           actor_name: str | None = None, ip: str | None = None) -> AuditLog:
    """Write an explicit audit row (flushed with the caller's transaction)."""
    row = AuditLog(at=utcnow(), actor=actor_name or current_actor(db), action=action, entity=entity,
                   entity_id=entity_id, before_json=before, after_json=after,
                   ip=ip or _current_ip(db), building_id=building_id)
    db.add(row)
    return row


def _building_id_of(obj: Any) -> int | None:
    if obj.__tablename__ == "buildings":
        return obj.id
    return getattr(obj, "building_id", None)


@event.listens_for(Session, "after_flush")
def _audit_after_flush(session: Session, _ctx) -> None:
    rows: list[dict] = []
    now = utcnow()
    base = {"at": now, "created_at": now, "updated_at": now, "actor": current_actor(session), "ip": _current_ip(session)}

    def add(action: str, obj: Any, before: dict | None, after: dict | None) -> None:
        rows.append({**base, "action": action, "entity": obj.__tablename__, "entity_id": obj.id,
                     "before_json": before, "after_json": after, "building_id": _building_id_of(obj)})

    for obj in session.new:
        if getattr(obj, "__audited__", False):
            add("create", obj, None, snapshot(obj))
    for obj in session.dirty:
        if not getattr(obj, "__audited__", False) or not session.is_modified(obj):
            continue
        masked = getattr(obj, "__audit_masked__", ())
        before, after = {}, {}
        state = inspect(obj)
        for col in state.mapper.column_attrs:
            hist = state.attrs[col.key].history
            if not hist.has_changes():
                continue
            if col.key == "updated_at":
                continue
            old = hist.deleted[0] if hist.deleted else None
            new = hist.added[0] if hist.added else None
            if col.key in masked:
                old, new = (MASK if old is not None else None), (MASK if new is not None else None)
            before[col.key], after[col.key] = _jsonable(old), _jsonable(new)
        if after:
            add("update", obj, before, after)
    for obj in session.deleted:
        if getattr(obj, "__audited__", False):
            add("delete", obj, snapshot(obj), None)

    if rows:
        session.connection().execute(insert(AuditLog.__table__), rows)
