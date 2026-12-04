"""One-time code login over WhatsApp and session tokens."""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from app.adapters import factory
from app.core import auth, timeutil
from app.core import models as m
from tests.conftest import fresh


def last_code() -> str:
    body = factory.get_messaging().sent[-1]["payload"]["body"]
    return re.search(r"\b(\d{6})\b", body).group(1)


def local_phone(user: m.User) -> str:
    return "0" + user.person.phone_e164[4:]


def test_login_flow_with_code_from_the_mock_outbox(client, db, two_buildings):
    user = two_buildings["committee_a"]
    phone = local_phone(user)
    assert client.get("/auth/me").status_code == 401
    response = client.post("/auth/request-code", json={"phone": phone})
    assert response.status_code == 200
    sent = factory.get_messaging().sent
    assert len(sent) == 1 and sent[0]["to"] == user.person.phone_e164
    assert client.post("/auth/verify", json={"phone": phone, "code": "000000" if last_code() != "000000" else "111111"}).status_code == 401

    verified = client.post("/auth/verify", json={"phone": phone, "code": last_code()})
    assert verified.status_code == 200 and verified.json()["role"] == "committee"
    assert "httponly" in verified.headers["set-cookie"].lower()
    me = client.get("/auth/me")                       # the session cookie is now set on the client
    assert me.status_code == 200 and me.json()["building_ids"] == [two_buildings["a"].id]
    assert client.post("/auth/verify", json={"phone": phone, "code": last_code()}).status_code == 401, "a code works once"

    fresh(db)
    stored = db.get(m.User, user.id)
    assert stored.last_login_at is not None and stored.otp_hash is None
    actions = list(db.scalars(select(m.AuditLog.action).where(m.AuditLog.entity == "users").order_by(m.AuditLog.id)))
    assert actions == ["login_code_sent", "login_failed", "login"]
    client.post("/auth/logout")
    assert client.get("/auth/me").status_code == 401


def test_unknown_phone_gets_the_same_answer_and_no_message(client):
    known_shape = client.post("/auth/request-code", json={"phone": "050-9999999"})
    assert known_shape.status_code == 200 and factory.get_messaging().sent == []
    assert client.post("/auth/verify", json={"phone": "050-9999999", "code": "123456"}).status_code == 401
    assert client.post("/auth/request-code", json={"phone": "not a phone"}).status_code == 200


def test_code_expires_is_rate_limited_and_locks_after_too_many_attempts(client, db, two_buildings):
    user = two_buildings["admin"]
    phone = local_phone(user)
    start = timeutil.utcnow()
    with timeutil.frozen_time(start):
        client.post("/auth/request-code", json={"phone": phone})
        client.post("/auth/request-code", json={"phone": phone})
        assert len(factory.get_messaging().sent) == 1, "no second code within a minute"
        code = last_code()
        fresh(db)
        assert db.get(m.User, user.id).otp_hash != code, "the code is stored hashed"
    with timeutil.frozen_time(start + timedelta(minutes=11)):
        assert client.post("/auth/verify", json={"phone": phone, "code": code}).status_code == 401, "expired"
        client.post("/auth/request-code", json={"phone": phone})
        good = last_code()
        wrong = "000000" if good != "000000" else "111111"
        for _ in range(5):
            assert client.post("/auth/verify", json={"phone": phone, "code": wrong}).status_code == 401
        assert client.post("/auth/verify", json={"phone": phone, "code": good}).status_code == 401, "locked after 5 wrong tries"


def test_session_token_tampering_and_expiry(db, two_buildings):
    user = two_buildings["committee_a"]
    token = auth.create_session_token(user.id)
    assert auth.read_session_token(token) == user.id
    payload, signature = token.split(".")
    assert auth.read_session_token(payload + "." + signature[:-1] + ("0" if signature[-1] != "0" else "1")) is None
    forged = auth.create_session_token(two_buildings["admin"].id).split(".")[0] + "." + signature
    assert auth.read_session_token(forged) is None
    assert auth.read_session_token("garbage") is None and auth.read_session_token(None) is None
    with timeutil.frozen_time(timeutil.utcnow() + timedelta(hours=13)):
        assert auth.read_session_token(token) is None


def test_deactivated_user_loses_access(client, db, two_buildings):
    user = two_buildings["committee_a"]
    headers = {"Authorization": f"Bearer {auth.create_session_token(user.id)}"}
    assert client.get("/auth/me", headers=headers).status_code == 200
    db.get(m.User, user.id).active = False
    db.commit()
    assert client.get("/auth/me", headers=headers).status_code == 401
