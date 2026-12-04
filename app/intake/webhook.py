"""POST /webhooks/inbound-email (package 10): one received e-mail from the inbound-mail
provider. Same rules as the webhooks of app.core.webhooks:

  live   the provider's own signature is verified by its adapter (Mailgun: HMAC-SHA256 of
         timestamp + token with the webhook signing key); anything else gets 401 and nothing
         is stored. Not configured -> 503. A signed delivery seen before (the same token) is
         answered 200 and ignored.
  mock   a JSON body; when INBOUND_EMAIL_WEBHOOK_SECRET is set it must carry X-Signature
         (HMAC-SHA256 of the body), else unsigned requests are accepted (development, tests).

Answers: 200 stored or already known; 406 for a message that will never be accepted (not one
of our addresses, a malformed body): Mailgun does not retry a 406. The body is limited to
INBOUND_EMAIL_MAX_BYTES (413 beyond it).
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.adapters import factory
from app.adapters.base import EmailAttachment
from app.core import scheduler
from app.core.config import get_settings
from app.core.db import get_db
from app.core.webhooks import verify_signature
from app.intake import pipeline

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


async def _limited_body(request: Request) -> bytes:
    limit = get_settings().INBOUND_EMAIL_MAX_BYTES
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="body too large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="body too large")
        chunks.append(chunk)
    body = b"".join(chunks)
    request._body = body                      # so request.form() below parses what was read
    return body


@router.post("/inbound-email")
async def inbound_email_webhook(request: Request, db: Session = Depends(get_db)):
    settings = get_settings()
    provider = factory.get_inbound_email()
    body = await _limited_body(request)
    verify = getattr(provider, "verify_webhook", None)
    attachments: list[EmailAttachment] = []
    if callable(verify):
        if not settings.INBOUND_EMAIL_SIGNING_KEY or not settings.INBOUND_EMAIL_DOMAIN:
            raise HTTPException(status_code=503, detail="inbound e-mail is not configured")
        content_type = request.headers.get("content-type", "").lower()
        if "multipart/form-data" not in content_type and "application/x-www-form-urlencoded" not in content_type:
            raise HTTPException(status_code=401, detail="invalid signature")
        try:
            form = await request.form(max_files=40, max_fields=200, max_part_size=settings.INBOUND_EMAIL_MAX_BYTES)
        except Exception as exc:  # noqa: BLE001 - a body that cannot be parsed cannot be verified
            raise HTTPException(status_code=401, detail="invalid signature") from exc
        fields: dict = {}
        for key, value in form.multi_items():
            if isinstance(value, UploadFile):
                attachments.append(EmailAttachment(value.filename or key, value.content_type or "application/octet-stream",
                                                   await value.read()))
            else:
                fields.setdefault(key, value)
        if not verify(fields):
            raise HTTPException(status_code=401, detail="invalid signature")
        if not scheduler.claim_in_session(db, "inbound_email", f"inbound_email_token:{provider.replay_token(fields)}"):
            return {"status": "ok", "duplicate": True}
    else:
        secret = settings.INBOUND_EMAIL_WEBHOOK_SECRET
        if secret:
            if not verify_signature(secret, body, request.headers.get("x-signature")):
                raise HTTPException(status_code=401, detail="invalid signature")
        elif not settings.is_mock:
            raise HTTPException(status_code=503, detail="webhook secret is not configured")
        try:
            fields = json.loads(body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="invalid JSON") from exc
        if not isinstance(fields, dict):
            raise HTTPException(status_code=400, detail="JSON object expected")
    try:
        email = provider.parse_webhook(fields, attachments)
    except (ValueError, KeyError, TypeError) as exc:
        db.commit()                              # keep the replay claim: this delivery will never be valid
        return JSONResponse({"status": "rejected", "detail": f"malformed message: {exc}"[:200]}, status_code=406)
    result = pipeline.receive(db, email)
    db.commit()
    if result.message is None:
        return JSONResponse({"status": "rejected", "detail": "unknown recipient"}, status_code=406)
    return {"status": "ok", "duplicate": not result.created, "message_id": result.message.id,
            "message_status": result.message.status}
