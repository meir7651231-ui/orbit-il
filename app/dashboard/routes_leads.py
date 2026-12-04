"""Sales kit (package 7): the public landing page, the lead form and the price quote.

    GET  /landing/                 the static landing page of 07-sales/landing (also style.css, app.js, privacy.html)
    POST /leads                    lead form (JSON from the page's script, or a plain HTML form post)
    GET  /leads/{id}/quote.pdf     the lead's price quote; needs the signed token returned by POST /leads

Rules this module keeps (plan 2.7, 3.4, 4.1):
  * The quote is computed by code only, from the number of apartments: 39 NIS per apartment
    per month including VAT, not less than 590 NIS per building, first month free. The two
    prices are the defaults of the buildings table, the same numbers company_billing charges.
  * A lead is saved only with the visitor's explicit consent to be contacted about the
    quote. The consent (wording version, time, address) is written to audit_log. Nothing is
    sent to the lead from here: the owner calls back in person. There is no marketing
    message in this module and none may be added (plan 2.7, decision 3).
  * These routes are public: no session, the answer never contains data of other leads.

Command line (the owner, before a meeting):
    python -m app.dashboard.routes_leads --units 24 --out quote-24.pdf [--current-fee 100] [--address "הדקל 12, חולון"]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from html import escape
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing.expenses import VAT_RATE_PCT, vat_part
from app.core import audit, documents, files
from app.core.auth import RateLimiter, safe_equal
from app.core.config import REPO_ROOT, get_settings
from app.core.db import get_db
from app.core.models import Building, Lead
from app.core.phones import InvalidPhone, format_phone_local, normalize_phone
from app.core.timeutil import format_date, local_today, utcnow

router = APIRouter(tags=["leads"])
log = logging.getLogger(__name__)

LANDING_DIR = REPO_ROOT / "07-sales" / "landing"
LANDING_FILES = {"index.html": "text/html; charset=utf-8", "privacy.html": "text/html; charset=utf-8",
                 "style.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
                 # the brand mark (design/marketing): the page's icon, and the mark for anyone who links to it
                 "favicon.svg": "image/svg+xml", "mark.svg": "image/svg+xml", "mark-on-dark.svg": "image/svg+xml"}
WORKING_BRAND = "ועדי"                  # the name written in the static files; replaced by BRAND_NAME when served

# ---- price list (plan 3.4). One source: the defaults of the buildings table. -------------------
FEE_PER_UNIT_AGOROT: int = Building.__table__.c.fee_per_unit_agorot.default.arg
MIN_FEE_AGOROT: int = Building.__table__.c.min_fee_agorot.default.arg
# Published market price of committee management (plan 3.1, source: Midrag price list), per
# apartment per month BEFORE VAT. Shown only as a reference range, always with its source.
MARKET_LOW_AGOROT, MARKET_HIGH_AGOROT = 8_000, 12_000
MARKET_SOURCE_HE = "מחירון אתר מידרג"
MARKET_SOURCE_URL = "https://www.midrag.co.il/Content/Price/18485"

MIN_UNITS, MAX_UNITS = 2, 500
MAX_CURRENT_FEE_AGOROT = 200_000         # 2,000 NIS per apartment per month: beyond it the input is a typo

# ---- consent (plan 2.7) -------------------------------------------------------------------------
CONSENT_VERSION = "lead-form-1"
CONSENT_TEXT = ("אני מבקש/ת שתחזרו אליי בטלפון או בוואטסאפ בעניין הצעת המחיר לבניין שלי, "
                "וקראתי את הודעת הפרטיות.")
MANAGERS = {"committee": "ועד בית מתנדב", "company": "חברת ניהול", "none": "אין מי שמנהל כרגע", "other": "אחר"}

lead_limiter = RateLimiter()
LEADS_PER_ADDRESS_PER_HOUR = 8
LEADS_PER_HOUR_TOTAL = 60                # package 8: a ceiling that a forged X-Forwarded-For cannot get around
MAX_LEAD_BODY_BYTES = 20_000             # package 8: the form is a few hundred bytes; nothing bigger is read
DUPLICATE_WINDOW = timedelta(minutes=10)


# ---- the quote: pure arithmetic ----------------------------------------------------------------
@dataclass(frozen=True)
class Quote:
    units: int
    per_unit_agorot: int
    minimum_agorot: int
    monthly_agorot: int                  # what the building pays per month, including VAT
    vat_agorot: int
    minimum_applied: bool
    market_low_agorot: int               # the published market range for a building of this size, before VAT
    market_high_agorot: int
    current_fee_agorot: int | None       # per apartment per month, as the lead reported (None = not given)

    @property
    def net_agorot(self) -> int:
        return self.monthly_agorot - self.vat_agorot

    @property
    def current_monthly_agorot(self) -> int | None:
        return None if self.current_fee_agorot is None else self.current_fee_agorot * self.units

    @property
    def saving_agorot(self) -> int | None:
        """Per month against what the building reported it pays today (negative: we cost more)."""
        current = self.current_monthly_agorot
        return None if current is None else current - self.monthly_agorot


def monthly_fee_agorot(units: int) -> int:
    """The price rule: 39 NIS per apartment including VAT, not less than 590 NIS per building."""
    if units < 1:
        raise ValueError("units must be positive")
    return max(units * FEE_PER_UNIT_AGOROT, MIN_FEE_AGOROT)


def make_quote(units: int, current_fee_agorot: int | None = None) -> Quote:
    monthly = monthly_fee_agorot(units)
    return Quote(units=units, per_unit_agorot=FEE_PER_UNIT_AGOROT, minimum_agorot=MIN_FEE_AGOROT,
                 monthly_agorot=monthly, vat_agorot=vat_part(monthly),
                 minimum_applied=units * FEE_PER_UNIT_AGOROT < MIN_FEE_AGOROT,
                 market_low_agorot=units * MARKET_LOW_AGOROT, market_high_agorot=units * MARKET_HIGH_AGOROT,
                 current_fee_agorot=current_fee_agorot)


def ils(agorot: int) -> str:
    return f"{documents.format_ils(agorot)} ₪"


# ---- the quote: PDF ----------------------------------------------------------------------------
QUOTE_CSS = """
.q-total { background: #f5f5f7; border-radius: 7pt; padding: 12pt 14pt; margin: 12pt 0 4pt; }
.q-total .big { font-size: 22pt; font-weight: 700; letter-spacing: -0.02em; line-height: 1.3; margin-top: 2pt; }
.q-total .q-terms { font-size: 9pt; color: #48484d; margin-top: 5pt; }
.q-note { font-size: 8.5pt; color: #48484d; }
"""


def _comparison_html(q: Quote) -> str:
    market = (f"<p>לשם השוואה: לפי {MARKET_SOURCE_HE}, עמלת ניהול ועד בית בחברת ניהול (גבייה ותיקונים קטנים, "
              f"בלי ניקיון וגינון) היא {documents.format_ils(MARKET_LOW_AGOROT)}–{ils(MARKET_HIGH_AGOROT)} לדירה לחודש "
              f"<strong>לפני מע\"מ</strong>. בבניין של {q.units} דירות אלה {documents.format_ils(q.market_low_agorot)}–"
              f"{ils(q.market_high_agorot)} לחודש לפני מע\"מ. המחיר שלנו, {ils(q.monthly_agorot)}, כבר כולל מע\"מ. "
              f"לא בדקנו מה כלול אצל כל חברה, ולכן כדאי להשוות מול ההצעה או החשבונית שבידיכם.</p>"
              f'<p class="q-note">המקור: {escape(MARKET_SOURCE_URL)}</p>')
    current = q.current_monthly_agorot
    if current is None:
        return market
    if current == 0:
        own = (f"<p>לפי מה שמסרתם, הבניין אינו משלם היום דמי ניהול. במקרה כזה השירות הוא הוצאה חדשה של "
               f"{ils(q.monthly_agorot)} לחודש. מה שמקבלים תמורתה: הגבייה, המענה לדיירים, הטיפול בתקלות והדוחות "
               f"יורדים מהכתפיים של חברי הוועד.</p>")
    else:
        own = (f"<p>לפי מה שמסרתם, הבניין משלם היום על ניהול כ-{ils(q.current_fee_agorot)} לדירה לחודש, "
               f"כלומר כ-{ils(current)} לחודש לכל הבניין.</p>")
        saving = q.saving_agorot or 0
        if saving > 0:
            own += (f"<p><strong>ההפרש: כ-{ils(saving)} לחודש, כ-{ils(saving * 12)} בשנה.</strong> "
                    f"החישוב נשען על הסכום שמסרתם ולא נבדק מול חשבונית.</p>")
        elif saving < 0:
            own += (f"<p>במקרה שלכם המחיר שלנו גבוה ב-{ils(-saving)} לחודש ממה שאתם משלמים היום. "
                    f"כדאי להשוות מה כלול בכל אחת מההצעות לפני שמחליטים.</p>")
        else:
            own += "<p>המחיר שלנו זהה למה שאתם משלמים היום. כדאי להשוות מה כלול בכל אחת מההצעות.</p>"
    return own + market


def quote_html(q: Quote, *, contact_name: str = "", address: str = "", number: str = "", on: date | None = None) -> str:
    """The body of the quote (HTML fragment for documents.html_to_pdf)."""
    on = on or local_today()
    to_line = " · ".join(escape(part) for part in (contact_name, address) if part)
    minimum_row = ""
    if q.minimum_applied:
        minimum_row = (f"<tr><td>מינימום לבניין</td><td>{ils(q.minimum_agorot)} לחודש כולל מע\"מ. "
                       f"{q.units} דירות × {ils(q.per_unit_agorot)} הם {ils(q.units * q.per_unit_agorot)}, "
                       f"ולכן חל המינימום.</td></tr>")
    return f"""
<style>{QUOTE_CSS}</style>
{documents.masthead_html(f"ניהול בניין משותף · הצעת מחיר{f' מספר {number}' if number else ''} · {format_date(on)}")}
<h1>הצעת מחיר לניהול הבניין</h1>
{f"<p>לכבוד: {to_line}</p>" if to_line else ""}
<div class="q-total">
  <div>דמי ניהול חודשיים לבניין של {q.units} דירות</div>
  <div class="big">{ils(q.monthly_agorot)} לחודש, כולל מע"מ</div>
  <div class="q-terms">החודש הראשון חינם. אין דמי הקמה. אפשר לבטל בכל עת בהודעה של 30 יום.</div>
</div>
<h2>פירוט המחיר</h2>
<table>
  <tr><th>סעיף</th><th>פירוט</th></tr>
  <tr><td>מספר הדירות</td><td>{q.units}</td></tr>
  <tr><td>מחיר לדירה</td><td>{ils(q.per_unit_agorot)} לדירה לחודש, כולל מע"מ</td></tr>
  {minimum_row}
  <tr><td>סך הכול לחודש</td><td><strong>{ils(q.monthly_agorot)}</strong> כולל מע"מ (מתוכם מע"מ {VAT_RATE_PCT}%: {ils(q.vat_agorot)})</td></tr>
  <tr><td>החודש הראשון</td><td>0 ₪</td></tr>
  <tr><td>דמי הקמה, דמי הצטרפות, קנס יציאה</td><td>אין</td></tr>
</table>
<h2>השוואה למצב הקיים</h2>
{_comparison_html(q)}
<h2>מה כלול במחיר</h2>
<ul>
  <li>גבייה חודשית: בקשת תשלום לכל דירה, קבלה על כל תשלום, מעקב והתאמה לחשבון הבנק של הבניין.</li>
  <li>מענה לדיירים בוואטסאפ בכל שעה. עונה עוזר אוטומטי (בינה מלאכותית), ומאחוריו אדם שאליו עוברות פניות שדורשות שיקול דעת.</li>
  <li>טיפול בתקלות ברכוש המשותף: פתיחת קריאה, פנייה לבעלי מקצוע, השוואת הצעות מחיר ומעקב עד שהתקלה נסגרת.</li>
  <li>מוקד חירום בכל שעה: הזעקת בעל מקצוע כונן בהודעה ובשיחה, והסלמה אם אינו עונה.</li>
  <li>תזכורות לדירות שמאחרות בתשלום, והכנת החומר לנציגות.</li>
  <li>דוח הכנסות והוצאות בכל חודש, דוח חצי שנתי וחומר לאסיפה השנתית.</li>
  <li>לוח בקרה לחברי הנציגות עם כל הנתונים, החשבוניות והמסמכים.</li>
</ul>
<h2>מה לא כלול</h2>
<ul>
  <li>העבודה עצמה (ניקיון, גינון, תיקונים, בדיקות). היא נעשית בידי בעלי מקצוע, והבניין משלם להם ישירות את המחיר שנקבו, בלי תוספת ובלי עמלה לנו.</li>
  <li>עמלות סליקה על תשלום בכרטיס אשראי או באפליקציה. הן הוצאה של הבניין ומופיעות בדוח בשורה נפרדת. תשלום בהעברה בנקאית אינו כרוך בעמלה כזאת.</li>
  <li>ייעוץ וייצוג משפטי, תקלות בתוך דירה פרטית, סכסוכי שכנים, שיפוצים גדולים, שמירה וביטוח המבנה.</li>
</ul>
<h2>עיקרי התנאים</h2>
<ul>
  <li><strong>הכסף אצלכם.</strong> כל תשלום של דייר נכנס לחשבון בנק על שם הבניין. רק חברי הנציגות מורשים לחתום בו. לנו יש הרשאת צפייה בלבד, ואיננו מקבלים כסף מדיירים.</li>
  <li><strong>הנציגות מחליטה.</strong> הוצאה מעל התקרה שנקבעת בהסכם (ברירת המחדל: 500 ₪) דורשת אישור של חבר נציגות. מעל 3,000 ₪ מבקשים שלוש הצעות מחיר.</li>
  <li><strong>בלי התחייבות.</strong> הנציגות רשאית לסיים בכל עת בהודעה של 30 יום, בלי קנס. כל הנתונים והמסמכים נמסרים לה בתוך 14 יום בקבצים פתוחים.</li>
  <li><strong>שקיפות.</strong> לכל הכנסה קבלה, לכל הוצאה חשבונית, והכול פתוח לעיון בעלי הדירות.</li>
  <li><strong>עדכון מחיר</strong> רק בהודעה של 60 יום מראש, והנציגות רשאית לסיים לפני שהוא נכנס לתוקף.</li>
</ul>
<h2>מה השלב הבא</h2>
<ol>
  <li>שיחה או פגישה קצרה עם חברי הנציגות, כולל הדגמה חיה של המערכת.</li>
  <li>אסיפה כללית של בעלי הדירות. אנחנו מכינים את ההזמנה, טופס ייפוי הכוח ונוסח ההחלטה.</li>
  <li>חתימת הנציגות על הסכם הניהול. הנוסח המלא נמסר לעיון לפני האסיפה.</li>
  <li>חשבון בנק על שם הבניין (אם עוד אין), קובץ דירות, ומתחילים.</li>
</ol>
<p class="q-note">ההצעה מחושבת לפי המחירון ביום הפקתה ולפי מספר הדירות שנמסר. היא אינה הסכם: ההתקשרות נכנסת לתוקף רק אחרי החלטה של האסיפה הכללית וחתימת הנציגות על הסכם הניהול, ותנאי ההסכם הם הקובעים.</p>
"""


def quote_pdf(q: Quote, **kwargs) -> bytes:
    return documents.html_to_pdf(quote_html(q, **kwargs), title=f"הצעת מחיר - {get_settings().BRAND_NAME}")


# ---- input -------------------------------------------------------------------------------------
class LeadErrors(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("invalid lead")
        self.errors = errors


@dataclass
class LeadInput:
    contact_name: str
    phone_e164: str
    address: str
    units: int
    current_manager: str | None
    current_fee_agorot: int | None
    city: str | None = None
    email: str | None = None


def _clean(value: object, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _truthy(value: object) -> bool:
    return value is True or str(value).strip().lower() in ("1", "true", "on", "yes")


def parse_lead(data: dict) -> LeadInput:
    """Validate the form. Raises LeadErrors with a Hebrew message per field."""
    errors: dict[str, str] = {}
    name = _clean(data.get("contact_name"), 200)
    if len(name) < 2:
        errors["contact_name"] = "נא לכתוב שם."
    phone = ""
    try:
        phone = normalize_phone(_clean(data.get("phone"), 30))
    except InvalidPhone:
        errors["phone"] = "מספר הטלפון אינו תקין. דוגמה: \u2066050\u20111234567\u2069."   # isolates keep the number in order in RTL text
    address = ", ".join(part for part in (_clean(data.get("address"), 200), _clean(data.get("city"), 90)) if part)
    if len(address) < 3:
        errors["address"] = "נא לכתוב את כתובת הבניין."
    units = 0
    try:
        units = int(str(data.get("units_count") or "").strip())
    except ValueError:
        errors["units_count"] = "נא לכתוב את מספר הדירות בבניין."
    else:
        if not MIN_UNITS <= units <= MAX_UNITS:
            errors["units_count"] = f"מספר הדירות צריך להיות בין {MIN_UNITS} ל-{MAX_UNITS}."
    manager_key = _clean(data.get("current_manager"), 40)
    manager = MANAGERS.get(manager_key)
    if manager_key and manager is None:
        errors["current_manager"] = "נא לבחור מהרשימה."
    fee: int | None = None
    raw_fee = _clean(data.get("current_fee"), 20).replace(",", "").replace("₪", "").strip()
    if raw_fee:
        if re.fullmatch(r"\d{1,5}(\.\d{1,2})?", raw_fee):
            whole, _, cents = raw_fee.partition(".")
            fee = int(whole) * 100 + int((cents + "00")[:2])
            if fee > MAX_CURRENT_FEE_AGOROT:
                errors["current_fee"] = "הסכום נראה גבוה מדי. הכוונה למחיר לדירה אחת לחודש."
        else:
            errors["current_fee"] = "נא לכתוב סכום בשקלים, למשל 100."
    if not _truthy(data.get("consent")):
        errors["consent"] = "כדי שנוכל לחזור אליכם צריך לסמן את האישור."
    if errors:
        raise LeadErrors(errors)
    email = _clean(data.get("email"), 200) or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        errors["email"] = "כתובת הדוא\"ל אינה תקינה."
        raise LeadErrors(errors)
    return LeadInput(contact_name=name, phone_e164=phone, address=address, units=units,
                     current_manager=manager, current_fee_agorot=fee, city=_clean(data.get("city"), 90) or None, email=email)


# ---- storing -----------------------------------------------------------------------------------
def quote_token(lead_id: int) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"lead-quote:{lead_id}".encode(), hashlib.sha256).hexdigest()[:32]


def quote_url(lead_id: int) -> str:
    return f"/leads/{lead_id}/quote.pdf?t={quote_token(lead_id)}"


def save_lead(db: Session, lead_in: LeadInput, *, source: str = "landing", ip: str | None = None) -> tuple[Lead, Quote]:
    """Insert the lead, write its quote PDF and record the consent. A repeated submit of the
    same form (same phone, address and size within a few minutes) returns the first lead."""
    quote = make_quote(lead_in.units, lead_in.current_fee_agorot)
    since = utcnow() - DUPLICATE_WINDOW
    existing = db.scalar(select(Lead).where(Lead.phone == lead_in.phone_e164, Lead.address == lead_in.address,
                                            Lead.units_count == lead_in.units, Lead.created_at >= since)
                         .order_by(Lead.id.desc()))
    if existing is not None and existing.quote_pdf_path:
        return existing, make_quote(existing.units_count, existing.current_fee_agorot)
    lead = Lead(contact_name=lead_in.contact_name, phone=lead_in.phone_e164, address=lead_in.address,
                units_count=lead_in.units, current_manager=lead_in.current_manager,
                current_fee_agorot=lead_in.current_fee_agorot, status="new", source=source,
                city=lead_in.city, email=lead_in.email, consent_at=utcnow(), consent_version=CONSENT_VERSION)
    db.add(lead)
    db.flush()
    pdf = quote_pdf(quote, contact_name=lead.contact_name, address=lead.address or "", number=str(lead.id))
    key = files.make_key("leads", lead.id, filename="hatzaat-mechir.pdf")
    lead.quote_pdf_path = files.get_storage().save(key, pdf) or key
    audit.record(db, action="lead_consent", entity="leads", entity_id=lead.id, actor_name="public:lead-form", ip=ip,
                 after={"consent_version": CONSENT_VERSION, "consent_text": CONSENT_TEXT, "source": source,
                        "given_at": lead.consent_at.isoformat(), "monthly_quote_agorot": quote.monthly_agorot})
    db.flush()
    try:                                     # tell the owner (WhatsApp, operational); never fail the lead for it
        from app.dashboard import owner_push

        with db.begin_nested():
            owner_push.new_lead(db, lead, ils(quote.monthly_agorot))
    except Exception:  # noqa: BLE001
        log.exception("could not alert the owner about lead %s", lead.id)
    return lead, quote


# ---- HTTP: the lead form -----------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def _payload(request: Request) -> tuple[dict, bool]:
    """(fields, is_json). The page's script posts JSON; without JavaScript the browser posts the form."""
    declared = request.headers.get("content-length", "")
    if (declared.isdigit() and int(declared) > MAX_LEAD_BODY_BYTES) or len(await request.body()) > MAX_LEAD_BODY_BYTES:
        raise HTTPException(status_code=413, detail="הבקשה גדולה מדי")
    if "application/json" in request.headers.get("content-type", ""):
        try:
            body = await request.json()
        except ValueError:
            body = None
        return (body if isinstance(body, dict) else {}), True
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}, False


def _summary(lead_id: int, q: Quote) -> dict:
    return {"ok": True, "lead_id": lead_id, "units": q.units, "monthly_fee_ils": q.monthly_agorot / 100,
            "monthly_fee_text": ils(q.monthly_agorot), "minimum_applied": q.minimum_applied,
            "quote_url": quote_url(lead_id)}


def _page(title: str, body_html: str, status: int = 200) -> HTMLResponse:
    """A small self-contained answer page for browsers without JavaScript."""
    brand = escape(get_settings().BRAND_NAME)
    html = (f'<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
            f'<title>{escape(title)} | {brand}</title><link rel="stylesheet" href="/landing/style.css"></head>'
            f'<body><main class="wrap answer"><p class="brand">{brand}</p><h1>{escape(title)}</h1>{body_html}'
            f'<p><a href="/landing/">חזרה לדף הראשי</a></p></main></body></html>')
    return HTMLResponse(html, status_code=status, headers=_SECURITY_HEADERS)


@router.post("/leads")
def create_lead(request: Request, payload: tuple[dict, bool] = Depends(_payload), db: Session = Depends(get_db)) -> Response:
    data, is_json = payload
    if _clean(data.get("website"), 200):                 # honeypot: people never see this field
        return JSONResponse({"ok": True}) if is_json else _page("תודה", "<p>הפרטים התקבלו.</p>")
    if (not lead_limiter.allow(_client_ip(request), LEADS_PER_ADDRESS_PER_HOUR, 3600)
            or not lead_limiter.allow("*all*", LEADS_PER_HOUR_TOTAL, 3600)):
        message = "התקבלו יותר מדי פניות מהמחשב הזה. אפשר לנסות שוב בעוד שעה, או להתקשר אלינו."
        if is_json:
            return JSONResponse({"ok": False, "errors": {"form": message}}, status_code=429)
        return _page("לא הצלחנו לקבל את הפנייה", f"<p>{message}</p>", status=429)
    try:
        lead_in = parse_lead(data)
    except LeadErrors as exc:
        if is_json:
            return JSONResponse({"ok": False, "errors": exc.errors}, status_code=422)
        items = "".join(f"<li>{escape(text)}</li>" for text in exc.errors.values())
        return _page("חסרים כמה פרטים", f'<ul>{items}</ul><p>אפשר לחזור אחורה בדפדפן, לתקן ולשלוח שוב.</p>', status=422)
    lead, quote = save_lead(db, lead_in, ip=_client_ip(request))
    db.commit()
    summary = _summary(lead.id, quote)
    if is_json:
        return JSONResponse(summary, status_code=201)
    return _page("תודה, הפרטים התקבלו", (
        f"<p>דמי הניהול לבניין של {quote.units} דירות: <strong>{ils(quote.monthly_agorot)} לחודש, כולל מע\"מ</strong>. "
        f"החודש הראשון חינם.</p>"
        f'<p><a class="btn" href="{escape(summary["quote_url"])}">להורדת הצעת המחיר (PDF)</a></p>'
        f'<p>נחזור אליכם בטלפון <span dir="ltr">{escape(format_phone_local(lead.phone))}</span> כדי לתאם שיחה קצרה.</p>'), status=201)


@router.get("/leads/{lead_id}/quote.pdf")
def lead_quote(lead_id: int, t: str = "", db: Session = Depends(get_db)) -> Response:
    lead = db.get(Lead, lead_id)
    storage = files.get_storage()
    if (not safe_equal(t, quote_token(lead_id)) or lead is None or not lead.quote_pdf_path
            or not storage.exists(lead.quote_pdf_path)):
        return JSONResponse({"detail": "הקובץ לא נמצא"}, status_code=404)
    return Response(storage.read(lead.quote_pdf_path), media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="hatzaat-mechir-{lead_id}.pdf"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ---- HTTP: the landing page ----------------------------------------------------------------------
_SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
}


def landing_file(name: str) -> bytes:
    """A file of the landing page, with the working brand name replaced by BRAND_NAME."""
    data = (LANDING_DIR / name).read_bytes()
    brand = get_settings().BRAND_NAME
    if brand != WORKING_BRAND and name.endswith((".html", ".js")):
        data = data.decode("utf-8").replace(WORKING_BRAND, escape(brand)).encode("utf-8")
    return data


@router.get("/landing", include_in_schema=False)
def landing_redirect() -> RedirectResponse:
    return RedirectResponse("/landing/", status_code=308)


@router.get("/landing/", include_in_schema=False)
@router.get("/landing/{name}", include_in_schema=False)
def landing(name: str = "index.html") -> Response:
    media_type = LANDING_FILES.get(name)
    if media_type is None or not (LANDING_DIR / name).is_file():
        return JSONResponse({"detail": "הדף לא נמצא"}, status_code=404)
    return Response(landing_file(name), media_type=media_type,
                    headers={**_SECURITY_HEADERS, "Cache-Control": "public, max-age=300"})


# ---- command line ------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a price quote PDF for a building of N apartments.")
    parser.add_argument("--units", type=int, required=True)
    parser.add_argument("--out", required=True, help="path of the PDF to write")
    parser.add_argument("--current-fee", type=float, help="what the building pays today, NIS per apartment per month")
    parser.add_argument("--name", default="", help="contact name printed on the quote")
    parser.add_argument("--address", default="", help="building address printed on the quote")
    args = parser.parse_args(argv)
    if not MIN_UNITS <= args.units <= MAX_UNITS:
        parser.error(f"--units must be between {MIN_UNITS} and {MAX_UNITS}")
    fee = None if args.current_fee is None else round(args.current_fee * 100)
    quote = make_quote(args.units, fee)
    Path(args.out).write_bytes(quote_pdf(quote, contact_name=args.name, address=args.address))
    print(f"{args.units} apartments: {ils(quote.monthly_agorot)} per month incl. VAT -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
