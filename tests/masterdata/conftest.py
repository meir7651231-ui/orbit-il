"""Helpers of the master-data tests (package 9): a small world of two buildings, and form
posts that authenticate with a Bearer token (no CSRF needed; the CSRF field of the forms is
checked separately, through a real cookie login, in test_screens.py)."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core import models as m
from app.dashboard import web
from tests.conftest import auth_headers, make_building, make_phone, make_user

HTML = {"Accept": "text/html"}


def headers(user: m.User) -> dict:
    return {**auth_headers(user), **HTML}


def get(client, user: m.User, path: str):
    return client.get(path, headers=headers(user), follow_redirects=False)


def post(client, user: m.User | None, path: str, data: dict | None = None, files=None):
    client.cookies.clear()
    return client.post(path, data=data or {}, files=files, headers=headers(user) if user else HTML, follow_redirects=False)


def flash(response) -> tuple[str, str]:
    """('ok' | 'err', the Hebrew sentence) that the next page shows after a form post."""
    assert response.status_code == 303, f"{response.status_code}: {response.text[-600:]}"
    decoded = web._decode_flash(response.cookies.get(web.FLASH_COOKIE))
    assert decoded is not None, "the redirect carries no message"
    return decoded


def ok(response) -> str:
    kind, text = flash(response)
    assert kind == "ok", text
    return text


def err(response) -> str:
    kind, text = flash(response)
    assert kind == "err", text
    return text


def audit_rows(db, action: str, **filters) -> list[m.AuditLog]:
    stmt = select(m.AuditLog).where(m.AuditLog.action == action)
    for key, value in filters.items():
        stmt = stmt.where(getattr(m.AuditLog, key) == value)
    return list(db.scalars(stmt.order_by(m.AuditLog.id)))


def add_person(db, name: str, phone: str | None = None) -> m.Person:
    person = m.Person(full_name=name, phone_e164=phone or make_phone())
    db.add(person)
    db.flush()
    return person


def units_of(db, building: m.Building) -> list[m.Unit]:
    return list(db.scalars(select(m.Unit).where(m.Unit.building_id == building.id).order_by(m.Unit.id)))


@pytest.fixture
def world(db):
    """Building A (active, 3 units) with a chair who may approve and a member who may not,
    building B with its own committee, the company owner, and an apartment owner of A."""
    a = make_building(db, "אלף")
    b = make_building(db, "בית")
    chair = make_user(db, "committee", a, "יושבת ראש א")
    member = make_user(db, "committee", None, "חברה בלי הרשאה")
    db.add(m.CommitteeMember(building_id=a.id, person_id=member.person_id, role=m.CommitteeRole.MEMBER,
                             can_approve=False, is_bank_signatory=False))
    data = {"a": a, "b": b, "chair": chair, "member": member, "committee_b": make_user(db, "committee", b, "ועד ב"),
            "admin": make_user(db, "admin", None, "מנהל החברה"), "owner": make_user(db, "owner_viewer", a, "בעל דירה א")}
    db.commit()
    return data
