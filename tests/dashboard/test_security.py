"""The auth gaps package 2 left open: CSRF on forms, a rate limit on /auth/* and the
login screens, and revoking sessions from the server (logout, deactivation)."""
from __future__ import annotations

from sqlalchemy import select

from app.adapters import factory
from app.core import auth
from app.core import models as m
from app.core.config import get_settings
from tests.conftest import auth_headers, fresh
from tests.dashboard.conftest import HTML, csrf, hidden, last_code, login


def local_phone(user: m.User) -> str:
    return "0" + user.person.phone_e164[4:]


# ---- login screens --------------------------------------------------------------------------
def test_login_screen_flow_sets_an_http_only_cookie_and_lands_on_the_building(client, db, two_buildings):
    user = two_buildings["committee_a"]
    anonymous = client.get(f"/dashboard/{two_buildings['a'].id}", headers=HTML)
    assert anonymous.status_code == 401 and 'name="phone"' in anonymous.text, "a browser gets the login page, still as 401"
    assert client.get(f"/dashboard/{two_buildings['a'].id}").json() == {"detail": "נדרשת כניסה למערכת"}, "the API answer is unchanged"
    # EDITED by package 8 (docs/changes.md): "/" now sends a visitor to the landing page; the login screen
    # is where every protected screen sends him, which the lines below still check
    assert client.get("/", follow_redirects=False).headers["location"] == "/landing/"

    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    asked = client.post("/login", data={"phone": local_phone(user), "login_token": token}, headers=HTML)
    assert asked.status_code == 200 and "אם המספר רשום במערכת" in asked.text
    wrong = client.post("/login/verify", data={"phone": local_phone(user), "code": "000000" if last_code() != "000000" else "111111",
                                               "login_token": token}, headers=HTML)
    assert wrong.status_code == 401 and "הקוד שגוי" in wrong.text
    done = client.post("/login/verify", data={"phone": local_phone(user), "code": last_code(), "login_token": token},
                       headers=HTML, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == f"/dashboard/{two_buildings['a'].id}"
    cookie = done.headers["set-cookie"].lower()
    assert "session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    page = client.get(f"/dashboard/{two_buildings['a'].id}", headers=HTML)
    assert page.status_code == 200 and 'lang="he" dir="rtl"' in page.text
    for header, value in (("x-frame-options", "DENY"), ("x-content-type-options", "nosniff")):
        assert page.headers[header] == value
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert client.get(f"/dashboard/{two_buildings['b'].id}", headers=HTML).status_code == 403


def test_unknown_phone_gets_the_same_screen_and_no_message(client, db, two_buildings):
    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    known = client.post("/login", data={"phone": local_phone(two_buildings["admin"]), "login_token": token}, headers=HTML)
    sent = len(factory.get_messaging().sent)
    unknown = client.post("/login", data={"phone": "050-9999999", "login_token": token}, headers=HTML)
    assert unknown.status_code == known.status_code == 200 and len(factory.get_messaging().sent) == sent == 1
    strip = lambda text: text.replace("050-9999999", "X").replace(local_phone(two_buildings["admin"]), "X")  # noqa: E731
    assert strip(unknown.text) == strip(known.text)
    assert client.post("/login", data={"phone": "abc", "login_token": token}, headers=HTML).status_code == 422


def test_login_form_without_its_token_is_refused(client, db, two_buildings):
    phone = local_phone(two_buildings["committee_a"])
    client.get("/login", headers=HTML)
    assert client.post("/login", data={"phone": phone, "login_token": "forged"}, headers=HTML).status_code == 403
    assert client.post("/login", data={"phone": phone}, headers=HTML).status_code == 403
    assert factory.get_messaging().sent == []


# ---- CSRF ----------------------------------------------------------------------------------------
def test_csrf_token_is_required_for_cookie_sessions_and_not_for_bearer(client, db, two_buildings):
    building, user = two_buildings["a"], two_buildings["committee_a"]
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == building.id))
    db.add(m.Charge(building_id=building.id, unit_id=unit.id, period="2026-11", amount_agorot=35_000, description="חודשי"))
    db.commit()
    form = {"unit_id": str(unit.id), "amount": "100", "method": "cheque"}
    url = f"/dashboard/{building.id}/billing/payments"

    login(client, local_phone(user))
    assert client.post(url, data=form, headers=HTML).status_code == 403, "no token"
    assert client.post(url, data={**form, "csrf_token": "0" * 40}, headers=HTML).status_code == 403, "wrong token"
    assert client.post(f"/api/buildings/{building.id}/documents", data={"doc_type": "other"},
                       files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}).status_code == 403, "the JSON API too"
    fresh(db)
    assert db.scalar(select(m.Payment.id)) is None and db.scalar(select(m.Document.id)) is None

    token = csrf(client, f"/dashboard/{building.id}/billing")
    assert len(token) == 40
    ok = client.post(url, data={**form, "csrf_token": token}, headers=HTML, follow_redirects=False)
    assert ok.status_code == 303
    by_header = client.post(url, data=form, headers={**HTML, "X-CSRF-Token": token}, follow_redirects=False)
    assert by_header.status_code == 303
    fresh(db)
    assert len(list(db.scalars(select(m.Payment)))) == 2

    # the token belongs to the session: another user's token does not work here
    other_session = auth.create_session_token(two_buildings["admin"].id)
    assert client.post(url, data={**form, "csrf_token": auth.csrf_token_for(other_session)}, headers=HTML).status_code == 403

    # a request that authenticates with a Bearer header is not exposed to CSRF
    client.cookies.clear()
    assert client.post(url, data=form, headers={**auth_headers(user), **HTML}, follow_redirects=False).status_code == 303
    # and without any session the answer stays 401, not 403
    assert client.post(url, data=form).status_code == 401


def test_every_form_of_the_dashboard_carries_the_csrf_field(client, db, two_buildings):
    import re

    building = two_buildings["a"]
    login(client, local_phone(two_buildings["committee_a"]))
    checked = 0
    for screen in ("", "/units", "/billing", "/debtors", "/tickets", "/expenses", "/payment-batches", "/bank", "/documents",
                   "/reports", "/export"):
        page = client.get(f"/dashboard/{building.id}{screen}", headers=HTML).text
        for form in re.findall(r"<form[^>]*method=\"post\".*?</form>", page, re.S):
            assert 'name="csrf_token"' in form, f"{screen}: a POST form without the CSRF field"
            checked += 1
    assert checked >= 12


# ---- rate limit -----------------------------------------------------------------------------------
def test_auth_endpoints_and_login_screens_are_rate_limited_per_client(client, db, two_buildings):
    limit = get_settings().AUTH_RATE_LIMIT_MAX
    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    statuses = [client.post("/auth/verify", json={"phone": "050-9999999", "code": "123456"}).status_code for _ in range(limit)]
    assert set(statuses) == {401}
    blocked = client.post("/auth/verify", json={"phone": "050-9999999", "code": "123456"})
    assert blocked.status_code == 429 and "retry-after" in blocked.headers and "יותר מדי" in blocked.json()["detail"]
    assert client.post("/auth/request-code", json={"phone": "050-1111111"}).status_code == 429
    assert client.get("/auth/me").status_code == 429
    screen = client.post("/login", data={"phone": "050-1111111", "login_token": token}, headers=HTML)
    assert screen.status_code == 429 and "יותר מדי ניסיונות" in screen.text and 'dir="rtl"' in screen.text
    assert client.get("/health").status_code == 200, "only the login paths are limited"
    auth.auth_limiter.reset()
    assert client.post("/auth/verify", json={"phone": "050-9999999", "code": "123456"}).status_code == 401


def test_login_codes_per_phone_are_capped_per_hour(client, db, two_buildings):
    from datetime import timedelta

    from app.core import timeutil

    phone = local_phone(two_buildings["admin"])
    cap = get_settings().AUTH_CODES_PER_PHONE_PER_HOUR
    start = timeutil.utcnow()
    for attempt in range(cap + 3):
        with timeutil.frozen_time(start + timedelta(minutes=2 * attempt)):          # past the one-per-minute rule
            assert client.post("/auth/request-code", json={"phone": phone}).status_code == 200
    assert len(factory.get_messaging().sent) == cap, "the answer stays the same, but no more codes are sent"


# ---- session revocation -----------------------------------------------------------------------------
def test_logout_revokes_the_session_on_the_server(client, db, two_buildings):
    user = two_buildings["committee_a"]
    login(client, local_phone(user))
    stolen = client.cookies.get("session")                       # a copy of the session token, as an attacker would hold
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {stolen}"}).status_code == 200
    out = client.post("/logout", data={"csrf_token": csrf(client, f"/dashboard/{two_buildings['a'].id}")}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/login"
    client.cookies.clear()
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {stolen}"}).status_code == 401, "the old token is dead"
    assert client.get(f"/dashboard/{two_buildings['a'].id}", headers={"Authorization": f"Bearer {stolen}"}).status_code == 401
    fresh(db)
    assert db.get(m.User, user.id).sessions_valid_from is not None
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sessions_revoked")) is not None
    # a new login works, also in the very same instant
    login(client, local_phone(user))
    assert client.get("/auth/me").status_code == 200


def test_json_logout_revokes_too_and_other_users_are_untouched(client, db, two_buildings):
    a, b = two_buildings["committee_a"], two_buildings["committee_b"]
    token_a, token_b = auth.create_session_token(a.id), auth.create_session_token(b.id)
    assert client.post("/auth/logout", headers={"Authorization": f"Bearer {token_a}"}).status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token_a}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token_b}"}).status_code == 200
    assert client.post("/auth/logout").status_code == 200, "logging out without a session is harmless"


def test_admin_deactivates_a_user_and_old_sessions_stay_dead_after_reactivation(client, db, two_buildings):
    target, admin = two_buildings["committee_a"], two_buildings["admin"]
    old = {"Authorization": f"Bearer {auth.create_session_token(target.id)}"}
    assert client.get("/auth/me", headers=old).status_code == 200
    admin_headers = {**auth_headers(admin), **HTML}
    users_page = client.get("/admin/users", headers=admin_headers).text
    assert "ועד א" in users_page
    # deactivating needs the second step of the form: without `confirm` nothing happens
    assert f'action="/admin/users/{target.id}/deactivate"' in users_page and '<input type="hidden" name="confirm" value="1">' in users_page
    for unconfirmed in ({}, {"confirm": ""}, {"confirm": "yes"}):
        refused = client.post(f"/admin/users/{target.id}/deactivate", data=unconfirmed, headers=admin_headers, follow_redirects=False)
        assert refused.status_code == 303 and refused.headers["location"] == "/admin/users"
        assert client.get("/auth/me", headers=old).status_code == 200, "still active, still signed in"
    fresh(db)
    assert db.get(m.User, target.id).active is True
    assert not list(db.scalars(select(m.AuditLog.action).where(m.AuditLog.entity == "users", m.AuditLog.entity_id == target.id)))
    assert "צריך לאשר את ההשבתה" in client.post(f"/admin/users/{target.id}/deactivate", headers=admin_headers).text
    assert client.post(f"/admin/users/{target.id}/deactivate", data={"confirm": "1"}, headers=admin_headers, follow_redirects=False).status_code == 303
    assert client.get("/auth/me", headers=old).status_code == 401
    client.post("/auth/request-code", json={"phone": local_phone(target)})
    assert factory.get_messaging().sent == [], "a deactivated user gets no login code"

    assert client.post(f"/admin/users/{target.id}/activate", headers=admin_headers, follow_redirects=False).status_code == 303
    assert client.get("/auth/me", headers=old).status_code == 401, "reactivation does not revive the old session"
    login(client, local_phone(target))
    assert client.get("/auth/me").status_code == 200
    fresh(db)
    actions = list(db.scalars(select(m.AuditLog.action).where(m.AuditLog.entity == "users", m.AuditLog.entity_id == target.id)))
    assert "user_deactivated" in actions and "sessions_revoked" in actions and "user_activated" in actions

    # "end the open sessions" without deactivating
    current = client.cookies.get("session")
    client.cookies.clear()
    assert client.post(f"/admin/users/{target.id}/revoke", headers=admin_headers, follow_redirects=False).status_code == 303
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {current}"}).status_code == 401
    # the admin cannot lock himself out from this screen
    assert client.post(f"/admin/users/{admin.id}/deactivate", headers=admin_headers).status_code == 422


def test_a_form_sent_after_the_session_ended_leads_back_to_its_page_not_to_an_error(client, db, demo):
    """Signing in again after a POST was refused for lack of a session must not land on the POST's
    own address (GET there is an error page): it returns to the page the form was on."""
    base = f"/dashboard/{demo.id}"
    refused = client.post(f"{base}/billing/payments", data={"unit_id": "1", "amount": "50", "method": "cheque"},
                          headers={**HTML, "referer": f"http://testserver{base}/billing?period=2026-11"}, follow_redirects=False)
    assert refused.status_code == 401
    assert f'name="next" value="{base}/billing?period=2026-11"' in refused.text
    assert "הטופס לא נשמר" in refused.text
    # a referer of another site is never a place to go back to, and a GET keeps asking for its own page
    foreign = client.post(f"{base}/billing/payments", data={}, headers={**HTML, "referer": f"http://evil.example{base}/billing"},
                          follow_redirects=False)
    assert foreign.status_code == 401 and 'name="next" value=""' in foreign.text
    asked = client.get(f"{base}/billing", headers=HTML, follow_redirects=False)
    assert asked.status_code == 401 and f'name="next" value="{base}/billing"' in asked.text
