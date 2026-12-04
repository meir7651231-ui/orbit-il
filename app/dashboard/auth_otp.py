"""Login screens: a one-time code sent to the user's WhatsApp through the
MessagingProvider (app.core.auth does the work), then the session cookie.

Who can log in:
- a `users` row that is active (admin, committee, owner_viewer);
- a person without a `users` row who is a committee member of a building, or who
  currently OWNS a unit: the row is created on the first code request (role committee
  or owner_viewer). A tenant gets no access (plan 2.3 finding 23): the answer on the
  screen is the same, and no code is sent.

The forms carry a CSRF token: before login a double-submit cookie; after login the
session's token (app.core.auth.get_current_user checks it on every unsafe request).
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, auth
from app.core.config import get_settings
from app.core.db import get_db
from app.core.models import CommitteeMember, Person, Unit, UnitPerson, UnitRole, User, UserRole
from app.core.phones import InvalidPhone, normalize_phone
from app.core.timeutil import local_today
from app.dashboard import web
from app.dashboard.web import render, setup  # noqa: F401  (setup is called by app.main)

router = APIRouter(tags=["login"])
LOGIN_CSRF_COOKIE = "login_csrf"
GENERIC_SENT = "אם המספר רשום במערכת, נשלח אליו עכשיו קוד כניסה בוואטסאפ. הקוד תקף לכמה דקות."


# ---- who may log in ---------------------------------------------------------------------
def ensure_user(db: Session, phone: str) -> User | None:
    """Create the `users` row of a committee member or an apartment owner who logs in for
    the first time. Returns the (existing or new) row, or None when this phone has no access."""
    try:
        e164 = normalize_phone(phone)
    except InvalidPhone:
        return None
    person = db.scalar(select(Person).where(Person.phone_e164 == e164))
    if person is None:
        return None
    user = db.scalar(select(User).where(User.person_id == person.id))
    is_committee = db.scalar(select(CommitteeMember.id).where(CommitteeMember.person_id == person.id)) is not None
    today = local_today()
    is_owner = db.scalar(
        select(UnitPerson.id).join(Unit, Unit.id == UnitPerson.unit_id)
        .where(UnitPerson.person_id == person.id, UnitPerson.role == UnitRole.OWNER,
               (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))) is not None
    if user is None:
        if not (is_committee or is_owner):
            return None
        user = User(person_id=person.id, role=UserRole.COMMITTEE if is_committee else UserRole.OWNER_VIEWER)
        db.add(user)
        db.flush()
        audit.record(db, action="user_created", entity="users", entity_id=user.id, actor_name=f"person:{person.id}",
                     after={"role": user.role.value, "how": "first_login"})
    elif user.role == UserRole.OWNER_VIEWER and is_committee and user.active:
        user.role = UserRole.COMMITTEE            # elected to the committee since the row was made
        audit.record(db, action="user_role_changed", entity="users", entity_id=user.id,
                     actor_name=f"person:{person.id}", after={"role": "committee"})
    return user


def home_url(user: auth.CurrentUser) -> str:
    if user.is_admin:
        return "/admin"
    if user.role == UserRole.COMMITTEE:
        ids = sorted(user.committee_building_ids)
        return f"/dashboard/{ids[0]}" if len(ids) == 1 else "/dashboard"
    return "/owner"


def safe_next(value: str | None) -> str | None:
    """Only a local path of one of our screens may be a redirect target."""
    if value and value.startswith(("/dashboard", "/admin", "/owner")) and "//" not in value and "\\" not in value:
        return value
    return None


# ---- the pre-login CSRF token (double-submit cookie) ----------------------------------------
def _login_token(request: Request) -> tuple[str, bool]:
    existing = request.cookies.get(LOGIN_CSRF_COOKIE)
    if existing and len(existing) >= 32:
        return existing, False
    return secrets.token_urlsafe(32), True


def _check_login_token(request: Request, submitted: str) -> bool:
    cookie = request.cookies.get(LOGIN_CSRF_COOKIE) or ""
    return bool(cookie) and auth.safe_equal(cookie, submitted or "")


def login_page(request: Request, *, status: int = 200, step: str = "phone", phone: str = "", next_url: str | None = None,
               note: str | None = None, error: str | None = None) -> HTMLResponse:
    token, is_new = _login_token(request)
    response = render(request, "login.html", status=status, step=step, phone=phone, next_url=safe_next(next_url) or "",
                      note=note, error=error, login_token=token)
    if is_new:
        response.set_cookie(LOGIN_CSRF_COOKIE, token, max_age=3600, httponly=True, samesite="strict",
                            secure=get_settings().APP_ENV == "production")
    return response


# ---- routes -----------------------------------------------------------------------------------
@router.get("/", include_in_schema=False)
def root(request: Request, db: Session = Depends(get_db)) -> Response:
    """What "/" serves (package 8 decision): the landing page for a visitor, the dashboard for a
    user who is logged in. Without the landing files (not copied into the image) it is the login screen."""
    from app.dashboard import routes_leads

    current, _ = auth.resolve_session(request, db)
    if current:
        return RedirectResponse(home_url(current), status_code=303)
    has_landing = (routes_leads.LANDING_DIR / "index.html").is_file()
    return RedirectResponse("/landing/" if has_landing else "/login", status_code=303)


@router.get("/dashboard", include_in_schema=False)
def dashboard_home(request: Request, user: auth.CurrentUser = Depends(auth.get_current_user),
                   db: Session = Depends(get_db)) -> Response:
    """Where a logged-in user starts. A committee member of several buildings chooses one."""
    from app.core.models import Building

    if user.role == UserRole.COMMITTEE and len(user.committee_building_ids) != 1:
        buildings = list(db.scalars(select(Building).where(Building.id.in_(user.committee_building_ids)).order_by(Building.name)))
        return render(request, "choose_building.html", user=user, buildings=buildings)
    return RedirectResponse(home_url(user), status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str | None = None, db: Session = Depends(get_db)) -> Response:
    current, _ = auth.resolve_session(request, db)
    if current is not None:
        return RedirectResponse(safe_next(next) or home_url(current), status_code=303)
    return login_page(request, next_url=next)


@router.post("/login", response_class=HTMLResponse, dependencies=[Depends(auth.rate_limit_auth)])
def login_request_code(request: Request, phone: str = Form(""), login_token: str = Form(""), next: str = Form(""),
                       db: Session = Depends(get_db)) -> Response:
    if not _check_login_token(request, login_token):
        return login_page(request, status=403, next_url=next, error="הטופס פג תוקף. נא לנסות שוב.")
    phone = phone.strip()
    try:
        normalize_phone(phone)
    except InvalidPhone:
        return login_page(request, status=422, phone=phone, next_url=next,
                          error="מספר הטלפון אינו תקין. יש להקליד מספר נייד, למשל 050-1234567.")
    if auth.phone_code_allowed(phone):
        ensure_user(db, phone)
        auth.request_login_code(db, phone)
        db.commit()
    # the same answer whether or not the number is registered, so numbers cannot be probed
    return login_page(request, step="code", phone=phone, next_url=next, note=GENERIC_SENT)


@router.post("/login/verify", response_class=HTMLResponse, dependencies=[Depends(auth.rate_limit_auth)])
def login_verify(request: Request, phone: str = Form(""), code: str = Form(""), login_token: str = Form(""),
                 next: str = Form(""), db: Session = Depends(get_db)) -> Response:
    if not _check_login_token(request, login_token):
        return login_page(request, status=403, next_url=next, error="הטופס פג תוקף. נא לנסות שוב.")
    user = auth.verify_login_code(db, phone.strip(), "".join(ch for ch in code if ch.isdigit()))
    db.commit()                                    # keeps the failed-attempt counter too
    if user is None:
        return login_page(request, status=401, step="code", phone=phone.strip(), next_url=next,
                          error="הקוד שגוי או שפג תוקפו. אפשר לבקש קוד חדש.")
    token = auth.create_session_token(user.id, after=user.sessions_valid_from)
    current = auth.load_current_user(db, user.id)
    response = RedirectResponse(safe_next(next) or home_url(current), status_code=303)
    auth.set_session_cookie(response, token)
    response.delete_cookie(LOGIN_CSRF_COOKIE)
    return response


@router.post("/logout", include_in_schema=False)
def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    """Ends the session on the server too: every token of the user issued until now is refused."""
    auth.logout(request, db)
    db.commit()
    response = web.redirect("/login", ok="יצאת מהמערכת.")
    response.delete_cookie(auth.SESSION_COOKIE)
    return response
