"""Public pages that need no login (package 8).

    GET /privacy                    the residents' privacy notice (01-legal/privacy-notice.md, part ב)
                                    followed by the terms of use (01-legal/resident-terms.md).
                                    PRIVACY_NOTICE_URL points here; the first WhatsApp message links to it.
    GET /pay/thanks, /pay/cancelled where the clearing company sends the payer back after the payment page
    GET /media/audio/{key}.mp3      the recorded emergency announcement, fetched by the telephony provider

Everything here is static text or a fixed file: no session, no database, no data of any
building or person. The pages are plain HTML with the landing page's stylesheet-free markup
and a strict Content-Security-Policy.

What "/" serves (decided here, see app.dashboard.auth_otp.root): a visitor who is not logged
in is sent to the landing page (/landing/); a logged-in user to their dashboard.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from app.core import documents
from app.core.config import get_settings
from app.core.timeutil import format_date, local_today

router = APIRouter(tags=["public"])
log = logging.getLogger(__name__)
_SECRET_IN_URL = re.compile(r"([?&](?:key|t|hub\.verify_token)=)[^&\s\"]+")


class RedactSecretsInAccessLog(logging.Filter):
    """The payments notify URL carries a secret key (Grow signs nothing), the quote link a token
    and Meta's handshake our verify word. uvicorn's access log prints the full request line, so
    the values are masked before they are written (package 8 security review)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_SECRET_IN_URL.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True


def setup(app) -> None:
    """Called by app.main: the access-log filter, and Strict-Transport-Security in production."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactSecretsInAccessLog) for f in access.filters):
        access.addFilter(RedactSecretsInAccessLog())
    if get_settings().APP_ENV != "production" or getattr(app.state, "hsts_setup", False):
        return
    app.state.hsts_setup = True

    @app.middleware("http")
    async def hsts(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response
AUDIO_DIR = Path(__file__).resolve().parents[1] / "dispatch" / "static" / "audio"
PRIVACY_VERSION = "1.0"

_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                                "form-action 'none'; base-uri 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
    "Cache-Control": "public, max-age=300",
}
_CSS = ("body{font-family:system-ui,'Segoe UI',Arial,sans-serif;line-height:1.7;color:#1c2b26;background:#f6f8f7;margin:0}"
        "main{max-width:46rem;margin:0 auto;padding:1.25rem;background:#fff;min-height:100vh;box-sizing:border-box}"
        "h1{font-size:1.5rem;color:#1f5f4a}h2,h3{font-size:1.1rem;color:#1f5f4a;margin-top:1.6rem}"
        "table{border-collapse:collapse;width:100%}td,th{border:1px solid #cdd8d3;padding:.4rem;text-align:right;vertical-align:top}"
        ".brand{font-weight:700;color:#1f5f4a}.muted{color:#55655f;font-size:.9rem}a{color:#1f5f4a}"
        "blockquote{margin:1rem 0;padding:.5rem 1rem;border-inline-start:4px solid #c9a227;background:#fbf7e6}")


def page(title: str, body_html: str, status: int = 200) -> HTMLResponse:
    brand = escape(get_settings().BRAND_NAME)
    html = (f'<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)} | {brand}</title><style>{_CSS}</style></head>'
            f'<body><main><p class="brand">{brand}</p>{body_html}</main></body></html>')
    return HTMLResponse(html, status_code=status, headers=_HEADERS)


def _legal_html(template: str, section_title_part: str | None) -> str:
    """One legal template as HTML: instructions to the system removed, merge fields filled
    with the values that do not depend on a building."""
    settings = get_settings()
    text = documents.load_template(template)
    if section_title_part:
        chosen = [body for title, body in documents.split_sections(text) if section_title_part in title]
        if chosen:
            text = chosen[0]
    text = documents.strip_instructions(text)
    context = {"brand_name": settings.BRAND_NAME, "privacy_notice_url": settings.PRIVACY_NOTICE_URL,
               "privacy_notice_version": PRIVACY_VERSION, "today_date": format_date(local_today()),
               "building_address": "הבניין שלך", "committee_chair_name": "יושב/ת ראש נציגות הבניין"}
    filled, _missing = documents.fill(text, context, strict=False, for_markdown=True)
    return documents.markdown_to_html(filled)


@lru_cache(maxsize=4)
def _privacy_body(brand: str, url: str, day: str) -> str:
    notice = _legal_html("privacy-notice", "הודעת הפרטיות המלאה")
    terms = _legal_html("resident-terms", None)
    return f'{notice}<hr><div id="terms">{terms}</div>'


@router.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
def privacy() -> HTMLResponse:
    settings = get_settings()
    return page("הודעת פרטיות ותנאי שימוש",
                _privacy_body(settings.BRAND_NAME, settings.PRIVACY_NOTICE_URL, local_today().isoformat()))


@router.get("/pay/thanks", response_class=HTMLResponse, include_in_schema=False)
def pay_thanks() -> HTMLResponse:
    return page("התשלום התקבל", "<h1>תודה, התשלום התקבל</h1><p>הקבלה תישלח אליך בוואטסאפ בדקות הקרובות. "
                                "אפשר לסגור את הדף.</p>")


@router.get("/pay/cancelled", response_class=HTMLResponse, include_in_schema=False)
def pay_cancelled() -> HTMLResponse:
    return page("התשלום לא הושלם", "<h1>התשלום לא הושלם</h1><p>לא בוצע חיוב. אפשר לחזור לקישור שקיבלת בוואטסאפ "
                                   "ולנסות שוב, או לשלם בהעברה בנקאית לחשבון הבניין.</p>")


@router.get("/media/audio/{name}", include_in_schema=False)
def audio(name: str) -> Response:
    key = name[:-4] if name.endswith(".mp3") else ""
    path = AUDIO_DIR / f"{key}.mp3"
    if not key or not key.replace("_", "").isalnum() or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return Response(path.read_bytes(), media_type="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})
