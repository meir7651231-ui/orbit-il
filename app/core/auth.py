"""Authentication and per-building authorisation.

Login: a one-time 6-digit code sent to the user's WhatsApp (plan 5.3 `users`), then a
signed session token kept in an HttpOnly cookie (also accepted as a Bearer token).
The login *screens* belong to package 6; this module provides the mechanism and a
small JSON API under /auth.

Authorisation rule for EVERY building-scoped route: put `{building_id}` in the path
and use `building_router()` (or the `require_building_access` dependency). Then:
- admin (the company owner): every building;
- committee: only buildings where the person is a committee member;
- owner_viewer: only routes that opt in with require_building_roles(..., "owner_viewer"),
  and only buildings where the person currently owns a unit;
- anyone else: 403 (also when the building does not exist, so nothing leaks).
tests/core/test_isolation.py walks all registered routes and fails if a route with
{building_id} is reachable by a committee user of another building.

Added by package 6 (docs/changes.md):
- session revocation: a token carries its issue time, and users.sessions_valid_from
  refuses every token issued at or before it (set on logout and on deactivation);
- CSRF: an unsafe request that is authenticated by the session COOKIE must carry the
  session's CSRF token (form field `csrf_token` or header X-CSRF-Token). A request that
  authenticates with an Authorization: Bearer header is not exposed to CSRF and needs none;
- a rate limit on /auth/* (and on the login screens of package 6), per client address,
  and a cap on login codes per phone number.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, messaging
from app.core.config import get_settings
from app.core.db import get_db
from app.core.models import CommitteeMember, Person, Unit, UnitPerson, UnitRole, User, UserRole
from app.core.phones import InvalidPhone, normalize_phone
from app.core.timeutil import local_today, utcnow

SESSION_COOKIE = "session"
OTP_RESEND_SECONDS = 60
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


# ----------------------------------------------------------------------------
# Tokens
# ----------------------------------------------------------------------------
def _sign(data: bytes) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def create_session_token(user_id: int, ttl_hours: int | None = None, *, after: datetime | None = None) -> str:
    """`after`: the user's sessions_valid_from; the new token is issued strictly later, so a
    login in the same instant as a logout still gets a valid session."""
    ttl = ttl_hours if ttl_hours is not None else get_settings().SESSION_TTL_HOURS
    now = utcnow()
    issued = _ms(now)
    if after is not None and issued <= _ms(after):
        issued = _ms(after) + 1
    payload = {"uid": user_id, "exp": int((now + timedelta(hours=ttl)).timestamp()), "iat": issued}
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=")
    return f"{raw.decode()}.{_sign(raw)}"


def read_session(token: str | None) -> dict | None:
    """The verified payload of a session token ({"uid", "exp", "iat"}), or None when the
    signature is wrong or the token expired. Revocation is checked against the user row
    (session_revoked), which needs the database."""
    if not token or "." not in token:
        return None
    raw, signature = token.rsplit(".", 1)
    if not safe_equal(_sign(raw.encode()), signature):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        if int(payload["exp"]) < int(utcnow().timestamp()):
            return None
        return {"uid": int(payload["uid"]), "exp": int(payload["exp"]), "iat": int(payload.get("iat", 0))}
    except (ValueError, KeyError, TypeError):
        return None


def read_session_token(token: str | None) -> int | None:
    payload = read_session(token)
    return payload["uid"] if payload else None


def session_revoked(user: User, payload: dict) -> bool:
    """True when the token was issued at or before the user's sessions_valid_from."""
    return user.sessions_valid_from is not None and payload.get("iat", 0) <= _ms(user.sessions_valid_from)


def revoke_sessions(db: Session, user_id: int, *, reason: str = "logout") -> User | None:
    """Refuse every session token of the user that exists now (all devices). Does not commit."""
    user = db.get(User, user_id)
    if user is None:
        return None
    user.sessions_valid_from = utcnow()
    audit.record(db, action="sessions_revoked", entity="users", entity_id=user.id,
                 actor_name=audit.current_actor(db), after={"reason": reason})
    return user


def set_user_active(db: Session, user_id: int, active: bool) -> User | None:
    """Deactivate (or reactivate) a dashboard user. Deactivation also revokes the open
    sessions, so they stay dead if the user is reactivated later. Does not commit."""
    user = db.get(User, user_id)
    if user is None:
        return None
    user.active = active
    if not active:
        user.otp_hash, user.otp_expires_at = None, None
        revoke_sessions(db, user.id, reason="deactivated")
    audit.record(db, action="user_activated" if active else "user_deactivated", entity="users", entity_id=user.id,
                 actor_name=audit.current_actor(db))
    return user


def csrf_token_for(session_token: str) -> str:
    """The CSRF token of a session: derived from the session token, so it needs no storage
    and dies with the session."""
    return _sign(f"csrf:{session_token}".encode())[:40]


# ----------------------------------------------------------------------------
# Rate limiting (in memory: the application is one process, plan 5.1)
# ----------------------------------------------------------------------------
class RateLimiter:
    """Sliding-window counter per key. Uses the monotonic clock, not timeutil, so a frozen
    test clock cannot stop the window from moving."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            if len(self._hits) > 10_000:                     # forget idle keys
                for stale in [k for k, v in self._hits.items() if not v or now - v[-1] > window_seconds]:
                    self._hits.pop(stale, None)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


auth_limiter = RateLimiter()
TOO_MANY = "יותר מדי ניסיונות כניסה. אפשר לנסות שוב בעוד כמה דקות."


def rate_limit_auth(request: Request) -> None:
    """Dependency of every /auth/* route and of the login screens: per client address."""
    settings = get_settings()
    client = request.client.host if request.client else "unknown"
    if not auth_limiter.allow(f"ip:{client}", settings.AUTH_RATE_LIMIT_MAX, settings.AUTH_RATE_LIMIT_WINDOW_SECONDS):
        raise HTTPException(status_code=429, detail=TOO_MANY,
                            headers={"Retry-After": str(settings.AUTH_RATE_LIMIT_WINDOW_SECONDS)})


def phone_code_allowed(phone: str) -> bool:
    """At most AUTH_CODES_PER_PHONE_PER_HOUR code requests per phone number, known or not."""
    try:
        key = normalize_phone(phone)
    except InvalidPhone:
        key = "invalid"
    return auth_limiter.allow(f"phone:{key}", get_settings().AUTH_CODES_PER_PHONE_PER_HOUR, 3600)


def _otp_hash(user_id: int, code: str) -> str:
    return _sign(f"otp:{user_id}:{code}".encode())


# ----------------------------------------------------------------------------
# One-time code login
# ----------------------------------------------------------------------------
def _user_by_phone(db: Session, phone: str) -> User | None:
    try:
        e164 = normalize_phone(phone)
    except InvalidPhone:
        return None
    return db.scalar(
        select(User).join(Person, Person.id == User.person_id)
        .where(Person.phone_e164 == e164, User.active.is_(True))
    )


def request_login_code(db: Session, phone: str) -> bool:
    """Create a code and send it by WhatsApp. Returns True if a code was sent.
    Callers must answer the same way either way, so phone numbers cannot be probed."""
    user = _user_by_phone(db, phone)
    if user is None:
        return False
    settings = get_settings()
    now = utcnow()
    if user.otp_expires_at is not None:
        issued_at = user.otp_expires_at - timedelta(minutes=settings.OTP_TTL_MINUTES)
        if (now - issued_at).total_seconds() < OTP_RESEND_SECONDS:
            return False
    code = f"{secrets.randbelow(1_000_000):06d}"
    user.otp_hash = _otp_hash(user.id, code)
    user.otp_expires_at = now + timedelta(minutes=settings.OTP_TTL_MINUTES)
    user.otp_attempts = 0
    # The real WhatsApp adapter recognises this text by LOGIN_CODE_RE and sends it as Meta's
    # authentication template (a free text is refused outside the 24-hour window).
    body = (f"קוד הכניסה שלך ל{settings.BRAND_NAME}: {code}\n"
            f"הקוד תקף ל-{settings.OTP_TTL_MINUTES} דקות. אם לא ביקשת קוד, אפשר להתעלם מההודעה.")
    messaging.send_text(db, user.person.phone_e164, body, proactive=False)
    audit.record(db, action="login_code_sent", entity="users", entity_id=user.id, actor_name=f"person:{user.person_id}")
    return True


def safe_equal(a: str | bytes | None, b: str | bytes | None) -> bool:
    """Constant-time comparison of two secrets. hmac.compare_digest raises TypeError for a str
    with non-ASCII characters, which turned a forged token into a 500 (package 8 security
    review); here everything is compared as bytes."""
    left = a.encode("utf-8", "surrogatepass") if isinstance(a, str) else (a or b"")
    right = b.encode("utf-8", "surrogatepass") if isinstance(b, str) else (b or b"")
    return hmac.compare_digest(left, right)


LOGIN_CODE_RE = re.compile(r"^קוד הכניסה שלך ל[^\n]*: (\d{6})\n")


def verify_login_code(db: Session, phone: str, code: str) -> User | None:
    """Check a code. On success the code is consumed and last_login_at is set."""
    user = _user_by_phone(db, phone)
    if user is None or user.otp_hash is None or user.otp_expires_at is None:
        return None
    settings = get_settings()
    if user.otp_expires_at < utcnow() or user.otp_attempts >= settings.OTP_MAX_ATTEMPTS:
        return None
    if not safe_equal(user.otp_hash, _otp_hash(user.id, str(code).strip())):
        user.otp_attempts += 1
        audit.record(db, action="login_failed", entity="users", entity_id=user.id, actor_name=f"person:{user.person_id}")
        return None
    user.otp_hash, user.otp_expires_at, user.otp_attempts = None, None, 0
    user.last_login_at = utcnow()
    audit.record(db, action="login", entity="users", entity_id=user.id, actor_name=f"person:{user.person_id}")
    return user


# ----------------------------------------------------------------------------
# Current user and building access
# ----------------------------------------------------------------------------
@dataclass
class CurrentUser:
    user_id: int
    person_id: int
    role: UserRole
    full_name: str = ""
    committee_building_ids: set[int] = field(default_factory=set)
    owned_building_ids: set[int] = field(default_factory=set)
    owned_unit_ids: set[int] = field(default_factory=set)
    csrf_token: str = ""          # set when the session came from the cookie (templates put it in forms)

    @property
    def is_admin(self) -> bool:
        return self.role == UserRole.ADMIN

    @property
    def actor(self) -> str:
        return f"person:{self.person_id}"

    def can_access_building(self, building_id: int, allow_owner_viewer: bool = False) -> bool:
        if self.is_admin:
            return True
        if self.role == UserRole.COMMITTEE:
            return building_id in self.committee_building_ids
        if self.role == UserRole.OWNER_VIEWER and allow_owner_viewer:
            return building_id in self.owned_building_ids
        return False


def load_current_user(db: Session, user_id: int) -> CurrentUser | None:
    user = db.get(User, user_id)
    if user is None or not user.active:
        return None
    current = CurrentUser(user_id=user.id, person_id=user.person_id, role=UserRole(user.role),
                          full_name=user.person.full_name)
    if current.role == UserRole.COMMITTEE:
        current.committee_building_ids = set(db.scalars(
            select(CommitteeMember.building_id).where(CommitteeMember.person_id == user.person_id)))
    if current.role in (UserRole.OWNER_VIEWER, UserRole.COMMITTEE):
        today = local_today()
        rows = db.execute(
            select(Unit.id, Unit.building_id).join(UnitPerson, UnitPerson.unit_id == Unit.id)
            .where(UnitPerson.person_id == user.person_id, UnitPerson.role == UnitRole.OWNER,
                   (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))).all()
        current.owned_unit_ids = {r[0] for r in rows}
        current.owned_building_ids = {r[1] for r in rows}
    return current


async def submitted_csrf_token(request: Request) -> str | None:
    """The CSRF token that came with an unsafe request: the X-CSRF-Token header, or the
    `csrf_token` field of a form. Only read when the request carries the session cookie."""
    if request.method not in UNSAFE_METHODS or not request.cookies.get(SESSION_COOKIE):
        return None
    header = request.headers.get(CSRF_HEADER)
    if header:
        return header
    content_type = request.headers.get("content-type", "")
    if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        form = await request.form()                 # cached on the request; the route reads it again
        value = form.get(CSRF_FIELD)
        return value if isinstance(value, str) else None
    return None


def resolve_session(request: Request, db: Session) -> tuple[CurrentUser | None, bool]:
    """(current user or None, True when the session came from the cookie).
    An Authorization: Bearer header wins over the cookie."""
    header = request.headers.get("authorization", "")
    via_cookie = not header.lower().startswith("bearer ")
    token = request.cookies.get(SESSION_COOKIE) if via_cookie else header[7:].strip()
    payload = read_session(token)
    if payload is None:
        return None, via_cookie
    user = db.get(User, payload["uid"])
    if user is None or not user.active or session_revoked(user, payload):
        return None, via_cookie
    current = load_current_user(db, user.id)
    if current is not None and via_cookie:
        current.csrf_token = csrf_token_for(token)
    return current, via_cookie


def get_current_user(request: Request, db: Session = Depends(get_db),
                     csrf: str | None = Depends(submitted_csrf_token)) -> CurrentUser:
    current, via_cookie = resolve_session(request, db)
    if current is None:
        raise HTTPException(status_code=401, detail="נדרשת כניסה למערכת")
    if via_cookie and request.method in UNSAFE_METHODS and not (
            csrf and safe_equal(csrf, current.csrf_token)):
        raise HTTPException(status_code=403, detail="הטופס פג תוקף. יש לרענן את הדף ולנסות שוב.")
    audit.bind_actor(db, current.actor, request.client.host if request.client else None)
    return current


def require_admin(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="אין הרשאה")
    return user


def require_building_access(building_id: int, user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    """Admin, or committee member of this building. Default guard for building routes."""
    if not user.can_access_building(building_id):
        raise HTTPException(status_code=403, detail="אין הרשאה לבניין הזה")
    return user


def require_building_roles(*roles: str):
    """Guard for routes that other roles may use, e.g. require_building_roles("committee",
    "owner_viewer"). Admin always passes. An owner_viewer passes only for a building where
    they own a unit; the route itself must still limit the data to user.owned_unit_ids."""
    allowed = {UserRole(r) for r in roles}

    def dependency(building_id: int, user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.is_admin:
            return user
        if user.role not in allowed or not user.can_access_building(building_id, allow_owner_viewer=True):
            raise HTTPException(status_code=403, detail="אין הרשאה לבניין הזה")
        return user

    return dependency


def building_router(prefix: str = "", *, guard=require_building_access, **kwargs) -> APIRouter:
    """APIRouter whose routes all live under <prefix>/{building_id} and are guarded.
    Later packages should create their building routes with this helper."""
    return APIRouter(prefix=f"{prefix}/{{building_id}}", dependencies=[Depends(guard)], **kwargs)


# ----------------------------------------------------------------------------
# Minimal JSON API (package 6 adds the HTML screens on top)
# ----------------------------------------------------------------------------
router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(rate_limit_auth)])


class CodeRequest(BaseModel):
    phone: str


class CodeVerify(BaseModel):
    phone: str
    code: str


@router.post("/request-code")
def api_request_code(body: CodeRequest, db: Session = Depends(get_db)) -> dict:
    if phone_code_allowed(body.phone):
        request_login_code(db, body.phone)
        db.commit()
    return {"status": "ok", "message": "אם המספר רשום במערכת, נשלח אליו קוד כניסה בוואטסאפ."}


@router.post("/verify")
def api_verify(body: CodeVerify, response: Response, db: Session = Depends(get_db)) -> dict:
    user = verify_login_code(db, body.phone, body.code)
    db.commit()   # keeps the failed-attempt counter too
    if user is None:
        raise HTTPException(status_code=401, detail="הקוד שגוי או שפג תוקפו")
    token = create_session_token(user.id, after=user.sessions_valid_from)
    set_session_cookie(response, token)
    return {"status": "ok", "token": token, "role": UserRole(user.role).value}


def set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(SESSION_COOKIE, token, max_age=settings.SESSION_TTL_HOURS * 3600, httponly=True,
                        samesite="lax", secure=settings.APP_ENV == "production")


def logout(request: Request, db: Session) -> None:
    """Revoke the caller's sessions on the server (all devices of that user). A request
    without a valid session changes nothing. Does not commit."""
    current, _via_cookie = resolve_session(request, db)
    if current is not None:
        audit.bind_actor(db, current.actor, request.client.host if request.client else None)
        revoke_sessions(db, current.user_id, reason="logout")


@router.post("/logout")
def api_logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    logout(request, db)
    db.commit()
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}


@router.get("/me")
def api_me(user: CurrentUser = Depends(get_current_user)) -> dict:
    return {"user_id": user.user_id, "person_id": user.person_id, "role": user.role.value,
            "full_name": user.full_name, "building_ids": sorted(user.committee_building_ids)}
