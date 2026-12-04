"""Routes that exist only with PROVIDER_MODE=mock (plan 5.4):
GET /mock/pay/{id}  - simulates the payer completing a payment link; fires the payments webhook logic
POST /mock/inbound  - injects an inbound WhatsApp message as if it came from the provider
"""
from __future__ import annotations

import uuid
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.mock_payments import MockPayments
from app.core import webhooks
from app.core.config import get_settings
from app.core.db import begin_immediate, get_db
from app.core.timeutil import utcnow

router = APIRouter(prefix="/mock", tags=["mock"])

_PAGE = """<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>body{{font-family:sans-serif;max-width:420px;margin:60px auto;padding:0 16px;text-align:center}}
.box{{border:1px solid #ccc;border-radius:8px;padding:24px}}.ok{{color:#0a6b2d}}.bad{{color:#a11}}</style></head>
<body><div class="box"><h1 class="{cls}">{title}</h1><p>{text}</p><p><small>דף תשלום לדוגמה (מצב mock). לא בוצע חיוב אמיתי.</small></p></div></body></html>"""


@router.get("/pay/{link_id}", response_class=HTMLResponse)
def mock_pay(link_id: str, method: str = "card", recurring: bool = False, db: Session = Depends(get_db)) -> HTMLResponse:
    provider = factory.get_payments()
    if not isinstance(provider, MockPayments):
        raise HTTPException(status_code=404)
    begin_immediate(db)     # as in the payments webhook: the receipt number is taken in this transaction
    payload = provider.build_webhook_payload(link_id, method=method, recurring=recurring)
    if payload is None:
        raise HTTPException(status_code=404, detail="קישור התשלום לא נמצא")
    try:
        webhooks.process_payment_payload(db, payload)
    except webhooks.WebhookRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    amount = f"{payload['amount_agorot'] / 100:,.2f}"
    link = provider.get_link(link_id) or {}
    if payload["status"] == "succeeded":
        html = _PAGE.format(title="התשלום התקבל", cls="ok",
                            text=f"שולמו {amount} ₪ עבור: {escape(str(link.get('description', '')))}. תודה.")
        return HTMLResponse(html)
    html = _PAGE.format(title="התשלום לא אושר", cls="bad",
                        text=f"החיוב על סך {amount} ₪ נדחה. אפשר לנסות שוב או לשלם בהעברה בנקאית.")
    return HTMLResponse(html, status_code=402)


class MockInbound(BaseModel):
    from_phone: str
    text: str = ""
    media_path: str | None = None
    provider_message_id: str | None = None


@router.post("/inbound")
def mock_inbound(body: MockInbound, request: Request, db: Session = Depends(get_db)) -> dict:
    # package 8 (security review): this route lets the caller write as ANY phone number. It exists
    # only in mock mode; in a production demo (ALLOW_MOCK_IN_PRODUCTION) it is open to the owner alone.
    if get_settings().APP_ENV == "production":
        from app.core import auth

        current, _ = auth.resolve_session(request, db)
        if current is None or not current.is_admin:
            raise HTTPException(status_code=403, detail="admin only")
    message = {"from_phone": body.from_phone, "text": body.text, "media_path": body.media_path,
               "provider_message_id": body.provider_message_id or f"mockin_{uuid.uuid4().hex[:16]}",
               "received_at": utcnow().isoformat()}
    result = webhooks.process_whatsapp_payload(db, {"messages": [message]})
    db.commit()
    return {**result, "provider_message_id": message["provider_message_id"]}
