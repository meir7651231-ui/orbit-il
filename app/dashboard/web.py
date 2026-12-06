"""Shared plumbing of the dashboard screens: templates, Hebrew labels and formatting,
flash messages, and the HTML versions of the 401 / 403 / 404 / 429 answers."""
from __future__ import annotations

import base64
import json
from datetime import date, datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.agent import handoff as handoff_mod
from app.agent import texts as agent_texts
from app.billing import claim_file, common
from app.core import files
from app.core.auth import CSRF_FIELD, CurrentUser
from app.core.config import get_settings
from app.core.timeutil import format_date, format_period, to_local

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
FLASH_COOKIE = "flash"

# ---- Hebrew labels -----------------------------------------------------------------
CATEGORY_HE = agent_texts.CATEGORY_HE
URGENCY_HE = agent_texts.URGENCY_HE
TICKET_STATUS_HE = {
    "new": "חדשה", "triaged": "נבדקה", "awaiting_quotes": "ממתינה להצעות מחיר", "awaiting_approval": "ממתינה לאישור הנציגות",
    "assigned": "הועברה לבעל מקצוע", "scheduled": "נקבע מועד", "in_progress": "בטיפול",
    "done_by_vendor": "בעל המקצוע דיווח שסיים", "verified": "הטיפול אושר", "closed": "נסגרה", "cancelled": "בוטלה",
    "escalated": "אצל מנהל החברה",
}
EVENT_HE = {
    "opened": "הקריאה נפתחה", "triage": "נבחר מסלול טיפול", "triaged": "נבדקה", "awaiting_quotes": "ממתינה להצעות מחיר",
    "awaiting_approval": "ממתינה לאישור הנציגות", "assigned": "שובץ בעל מקצוע", "scheduled": "נקבע מועד",
    "in_progress": "העבודה התחילה", "done_by_vendor": "בעל המקצוע דיווח שסיים", "verified": "הטיפול אושר",
    "closed": "הקריאה נסגרה", "cancelled": "הקריאה בוטלה", "escalated": "הועברה למנהל החברה",
    "vendor_contact": "פנייה לבעל מקצוע", "work_order_sent": "נשלחה הזמנת עבודה", "quotes_requested": "נשלחו בקשות להצעת מחיר",
    "quote_received": "התקבלה הצעת מחיר", "quote_no_response": "בעל מקצוע לא ענה לבקשת ההצעה", "quote_reminder": "תזכורת להצעת מחיר",
    "quote_chosen": "נבחרה הצעה", "comparison_pdf": "הופקה השוואת הצעות", "approval_requested": "נשלחה בקשת אישור לנציגות",
    "approval_followup": "תזכורת לנציגות על האישור", "approved": "הנציגות אישרה", "approval_rejected": "הנציגות דחתה",
    "vendor_unclear": "הודעה לא ברורה מבעל המקצוע", "vendor_declined": "בעל המקצוע סירב", "vendor_photo": "תמונה מבעל המקצוע",
    "vendor_skipped": "בעל מקצוע דולג", "rescheduled": "המועד שונה", "day_reminder": "תזכורת בוקר לבעל המקצוע",
    "completion_requested": "בעל המקצוע התבקש לדווח סיום", "work_order_followup": "מעקב אחרי הזמנת עבודה",
    "done_photo": "תמונת סיום", "satisfaction_asked": "הדייר נשאל אם התקלה טופלה", "satisfaction_answer": "תשובת הדייר",
    "invoice_received": "התקבלה חשבונית", "invoice_reminder": "תזכורת לחשבונית", "invoice_missing_owner": "חשבונית חסרה, דווח למנהל",
    "expense_recorded": "ההוצאה נרשמה", "vendor_rated": "דירוג בעל המקצוע עודכן", "recurring_done": "משימה תקופתית בוצעה",
    "report_added": "דיווח נוסף על אותה תקלה", "urgency_raised": "הדחיפות הועלתה", "photo_added": "נוספה תמונה",
    "note_added": "נוספה הערה", "detail_added": "נוסף פרט", "emergency_step": "צעד בשיגור חירום",
    "emergency_accepted": "כונן אישר הגעה", "incident_report": "הופק דוח אירוע",
    "new": "הקריאה חזרה למצב חדשה", "emergency_started": "התחיל שיגור חירום", "emergency_declined": "כונן מסר שאינו יכול להגיע",
    "eta": "בעל המקצוע מסר זמן הגעה", "voice_error": "שיחת החירום לכונן נכשלה", "notice_pending": "הודעה למדווחים ממתינה למשלוח",
}
EVENT_UNKNOWN_HE = "עדכון בקריאה"


def event_label(value) -> str:
    """The Hebrew name of a ticket event for the ticket's log. An event type that has no name yet (a
    new one, or an old row) is shown as a plain 'update', never as its internal identifier."""
    key = getattr(value, "value", value)
    return EVENT_HE.get(key) or EVENT_UNKNOWN_HE
DEBT_STAGE_HE = claim_file.STAGE_HE
DEBT_NEXT_HE = {
    "reminder1": "תזכורת שנייה (יום 20), אוטומטית", "reminder2": "הודעת פיגור רשמית (יום 30), אוטומטית",
    "notice": "העברה לרשימת חייבים לטיפול ושיחה אישית (יום 45)", "personal": "הכנת מכתב התראה לפני תביעה (יום 60)",
    "warning_letter": "ריכוז המסמכים לתביעה, 14 יום אחרי משלוח המכתב", "claim_ready": "החלטת הנציגות אם להגיש תביעה",
    "closed": "אין",
}
PLAN_STATUS_HE = claim_file.PLAN_STATUS_HE
EXPENSE_STATUS_HE = {"pending_approval": "ממתינה לאישור", "approved": "אושרה, ממתינה לרשימת תשלומים",
                     "in_payment_batch": "ברשימת תשלומים", "paid": "שולמה"}
CHARGE_STATUS_HE = {"open": "פתוח", "partial": "שולם חלקית", "paid": "שולם", "cancelled": "בוטל"}
CHARGE_TYPE_HE = common.CHARGE_TYPE_HE
METHOD_HE = common.METHOD_HE
BATCH_STATUS_HE = {"sent_to_committee": "ממתינה לביצוע ההעברות", "executed": "בוצעה"}
BANK_MATCH_HE = {"unmatched": "לא זוהתה", "auto": "זוהתה אוטומטית", "manual": "זוהתה ידנית", "ignored": "לא שייכת לפנקס"}
REPORT_STATUS_HE = {"draft": "ממתין לבדיקת מנהל החברה", "blocked": "חסום: יש פערים", "reviewed": "נבדק", "sent": "נשלח"}
BUILDING_STATUS_HE = {"lead": "ליד", "onboarding": "בקליטה", "active": "פעיל", "offboarding": "בסיום התקשרות", "closed": "סגור"}
COMMITTEE_ROLE_HE = agent_texts.COMMITTEE_ROLE_HE
USER_ROLE_HE = {"admin": "מנהל החברה", "committee": "חבר/ת נציגות", "owner_viewer": "בעל/ת דירה"}
UNIT_ROLE_HE = {"owner": "בעלים", "tenant": "שוכר/ת"}
DOC_TYPE_HE = {"fee_resolution": "החלטת אסיפה על גובה התשלום", "committee_appointment": "פרוטוקול מינוי הנציגות",
               "agreed_bylaws": "תקנון מוסכם", "land_registry_extract": "נסח טאבו", "delivery_proof": "אישור מסירה (דואר רשום)",
               "other": "אחר"}
JOB_STATUS_HE = {"running": "רצה", "done": "הסתיימה", "failed": "נכשלה"}
HANDOFF_STATUS_HE = {"pending": "ממתינה למענה", "taken": "בטיפול אנושי", "none": "סגורה"}
LEAD_STATUS_HE = {"new": "חדש", "contacted": "נוצר קשר", "quoted": "נשלחה הצעה", "won": "הצטרף", "lost": "לא הצטרף"}
VENDOR_REASON_HE = {"license_expired": "תוקף הרישיון פג", "insurance_expired": "תוקף הביטוח פג", "inactive": "לא פעיל"}
AGREEMENT_TYPE_HE = {"management": "הסכם ניהול", "privacy_notice_version": "הודעת פרטיות", "vendor_terms": "תנאי ספקים"}


# ---- formatting ----------------------------------------------------------------------
def ils(agorot: int | None) -> str:
    return common.ils(agorot) if agorot is not None else "—"


def fmt_date(value: date | datetime | str | None) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    return format_date(value)


def fmt_datetime(value: datetime | str | None) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    local = to_local(value)
    return f"{local.day}.{local.month}.{local.year} {local:%H:%M}"


def fmt_period(period: str | None) -> str:
    if period and common.PERIOD_RE.match(period):
        return format_period(period)
    return period or "—"


def fmt_phone(e164: str | None) -> str:
    if not e164:
        return "—"
    if e164.startswith("+972") and len(e164) >= 12:
        local = "0" + e164[4:]
        return f"{local[:3]}-{local[3:]}"
    return e164


def count_he(number: int, singular: str, plural: str) -> str:
    """'פער אחד' / '3 פערים': Hebrew puts 'one' after the noun."""
    return singular if number == 1 else f"{number} {plural}"


def _label(mapping: dict):
    def lookup(value) -> str:
        key = getattr(value, "value", value)
        return mapping.get(key, key if key is not None else "—")
    return lookup


env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=select_autoescape(["html"]),
                  trim_blocks=True, lstrip_blocks=True)
env.filters.update({
    "ils": ils, "count_he": count_he, "d": fmt_date, "dt": fmt_datetime, "period": fmt_period, "phone": fmt_phone,
    "category": _label(CATEGORY_HE), "urgency": _label(URGENCY_HE), "ticket_status": _label(TICKET_STATUS_HE),
    "event": event_label, "debt_stage": _label(DEBT_STAGE_HE), "debt_next": _label(DEBT_NEXT_HE),
    "plan_status": _label(PLAN_STATUS_HE), "expense_status": _label(EXPENSE_STATUS_HE),
    "charge_status": _label(CHARGE_STATUS_HE), "charge_type": _label(CHARGE_TYPE_HE), "method": _label(METHOD_HE),
    "batch_status": _label(BATCH_STATUS_HE), "bank_match": _label(BANK_MATCH_HE), "report_status": _label(REPORT_STATUS_HE),
    "building_status": _label(BUILDING_STATUS_HE), "committee_role": _label(COMMITTEE_ROLE_HE),
    "user_role": _label(USER_ROLE_HE), "unit_role": _label(UNIT_ROLE_HE), "doc_type": _label(DOC_TYPE_HE),
    "job_status": _label(JOB_STATUS_HE), "handoff_status": _label(HANDOFF_STATUS_HE),
    "handoff_topic": _label(handoff_mod.TOPIC_HE), "handoff_reason": _label(handoff_mod.REASON_HE),
    "lead_status": _label(LEAD_STATUS_HE), "vendor_reason": _label(VENDOR_REASON_HE),
    "agreement_type": _label(AGREEMENT_TYPE_HE),
})


# ---- flash messages (one-shot cookie) --------------------------------------------------
def _encode_flash(kind: str, text: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([kind, text], ensure_ascii=False).encode()).decode()


def _decode_flash(raw: str | None) -> tuple[str, str] | None:
    if not raw:
        return None
    try:
        kind, text = json.loads(base64.urlsafe_b64decode(raw.encode()))
        return (kind if kind in ("ok", "err") else "ok"), str(text)[:600]
    except (ValueError, TypeError):
        return None


def redirect(url: str, *, ok: str | None = None, err: str | None = None) -> RedirectResponse:
    """303 after a form POST, with a one-shot message for the next page."""
    response = RedirectResponse(url, status_code=303)
    if ok or err:
        response.set_cookie(FLASH_COOKIE, _encode_flash("err" if err else "ok", err or ok or ""), max_age=60,
                            httponly=True, samesite="lax", secure=get_settings().APP_ENV == "production")
    return response


def render(request: Request, template: str, *, user: CurrentUser | None = None, status: int = 200, **context) -> HTMLResponse:
    settings = get_settings()
    flash = _decode_flash(request.cookies.get(FLASH_COOKIE))
    html = env.get_template(template).render(
        request=request, user=user, brand=settings.BRAND_NAME, flash=flash, csrf_field=CSRF_FIELD,
        csrf_token=user.csrf_token if user else "", path=request.url.path, **context)
    response = HTMLResponse(html, status_code=status)
    if flash:
        response.delete_cookie(FLASH_COOKIE)
    return response


def file_response(key: str, *, filename: str | None = None, media_type: str | None = None, inline: bool = False) -> Response:
    """Serve a stored file. 404 (as HTTPException) when the key has no file."""
    storage = files.get_storage()
    if not key or not storage.exists(key):
        raise StarletteHTTPException(status_code=404, detail="הקובץ לא נמצא")
    return bytes_response(storage.read(key), filename or Path(key).name, media_type, inline=inline)


MEDIA_TYPES = {".pdf": "application/pdf", ".csv": "text/csv; charset=utf-8", ".zip": "application/zip",
               ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".txt": "text/plain; charset=utf-8",
               ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def bytes_response(data: bytes, filename: str, media_type: str | None = None, *, inline: bool = False) -> Response:
    suffix = Path(filename).suffix.lower()
    ascii_name = files.safe_filename(filename).encode("ascii", "ignore").decode() or f"file{suffix}"
    disposition = "inline" if inline and suffix == ".pdf" else "attachment"
    return Response(content=data, media_type=media_type or MEDIA_TYPES.get(suffix, "application/octet-stream"), headers={
        "Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ---- HTML error pages and security headers -----------------------------------------------
HTML_PREFIXES = ("/dashboard", "/admin", "/owner", "/login", "/logout")
ERROR_TITLES = {403: "אין הרשאה", 404: "הדף לא נמצא", 429: "יותר מדי ניסיונות", 400: "הבקשה לא התקבלה",
                413: "הקובץ גדול מדי", 415: "סוג הקובץ אינו נתמך", 422: "הבקשה לא התקבלה"}
# What the error page says when the error brings no explanation of its own: only the framework's
# English phrase ("Not Found"), or the title once more.
ERROR_HELP = {403: "לחשבון שלך אין גישה לדף הזה. אם זו טעות, אפשר לפנות למנהל החברה.",
              404: "הכתובת שגויה, או שהדף הוסר. אפשר לחזור לדף הראשי ולהמשיך משם.",
              429: "נשלחו יותר מדי בקשות בזמן קצר. אפשר לנסות שוב בעוד כמה דקות.",
              500: "משהו השתבש אצלנו והפעולה לא הושלמה. אפשר לנסות שוב בעוד רגע. אם התקלה חוזרת, נא לפנות למנהל החברה."}
ERROR_HELP_DEFAULT = "הפעולה לא הושלמה. אפשר לחזור לדף הראשי ולנסות שוב."
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; script-src 'self'; "
    # htmx sets an EMPTY style attribute while it swaps a boosted page; the hash below is the
    # hash of the empty string, so only an empty inline style is allowed, nothing else
    "style-src 'self' 'unsafe-hashes' 'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='; "
    "frame-ancestors 'none'; form-action 'self'; base-uri 'self'")


def error_detail(status: int, title: str, detail: object) -> str:
    """The sentence under the title of the error page: the handler's own Hebrew explanation when it
    gave one, otherwise a helpful default (never the framework's English phrase)."""
    try:
        stock = HTTPStatus(status).phrase
    except ValueError:
        stock = ""
    if isinstance(detail, str) and detail.strip() and detail not in (title, stock):
        return detail
    return ERROR_HELP.get(status, ERROR_HELP_DEFAULT)


def secure_headers(response: Response) -> Response:
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Cache-Control", "private, no-store")
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    return response


def wants_html(request: Request) -> bool:
    """A browser asking for one of our screens (the JSON API and tests keep getting JSON)."""
    path = request.url.path
    if not (path == "/" or path.startswith(HTML_PREFIXES)):
        return False
    return "text/html" in request.headers.get("accept", "")


def setup(app: FastAPI) -> None:
    """Called by app.main for the first dashboard module: browser-friendly error pages
    (the status codes stay exactly as the JSON API gives them) and security headers."""
    if getattr(app.state, "dashboard_setup", False):
        return
    app.state.dashboard_setup = True

    @app.exception_handler(StarletteHTTPException)
    async def html_errors(request: Request, exc: StarletteHTTPException):
        if not wants_html(request):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))
        if exc.status_code == 401:
            from app.dashboard import auth_otp

            # Where to go after signing in: the page that was asked for. A form that was sent after the
            # session ended cannot be sent again, and its address answers GET with an error, so there the
            # person returns to the page the form was on (the same site only), or to their home page.
            next_url = request.url.path
            if request.method not in ("GET", "HEAD"):
                referer = urlsplit(request.headers.get("referer") or "")
                same_site = referer.netloc == request.headers.get("host", "")
                next_url = referer.path + (f"?{referer.query}" if referer.query else "") if same_site else None
            return auth_otp.login_page(request, status=401, next_url=next_url,
                                       note="כדי להמשיך יש להיכנס למערכת." if request.method in ("GET", "HEAD")
                                       else "החיבור למערכת הסתיים, והטופס לא נשמר. אחרי הכניסה צריך למלא אותו שוב.")
        title = ERROR_TITLES.get(exc.status_code, "אירעה תקלה")
        response = render(request, "error.html", status=exc.status_code, title=title, code=exc.status_code,
                          detail=error_detail(exc.status_code, title, exc.detail))
        response.headers.update(getattr(exc, "headers", None) or {})          # Retry-After of a 429
        return response

    @app.exception_handler(Exception)
    async def html_server_error(request: Request, exc: Exception):
        """An unexpected failure: the error page instead of a bare line of text, with nothing about the
        failure itself on it. Starlette still raises the exception afterwards, so it reaches the log."""
        if not wants_html(request):
            return secure_headers(PlainTextResponse("Internal Server Error", status_code=500))
        # this answer does not pass through the middleware below, so it sets the headers itself
        return secure_headers(render(request, "error.html", status=500, title="אירעה תקלה", code=500,
                                     detail=ERROR_HELP[500]))

    @app.exception_handler(RequestValidationError)
    async def html_validation_errors(request: Request, exc: RequestValidationError):
        """A form of the screens that arrived with a missing or malformed field (package 9): a
        Hebrew page instead of FastAPI's JSON. The JSON API keeps its JSON answer."""
        if not wants_html(request):
            return await request_validation_exception_handler(request, exc)
        return render(request, "error.html", status=422, title=ERROR_TITLES[422], code=422, back=True,
                      detail="אחד השדות בטופס חסר או שאינו תקין (למשל אותיות בשדה של מספר). "
                             "אפשר לחזור לדף הקודם, לתקן ולשלוח שוב. דבר לא נשמר.")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith(HTML_PREFIXES):
            secure_headers(response)
        return response
