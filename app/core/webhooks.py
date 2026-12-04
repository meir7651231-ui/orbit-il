"""Webhook endpoints (plan 5.4) and their idempotent processing.

Package 2 stores the raw fact exactly once and then calls the hooks of app/core/hooks.py:
- WhatsApp: each inbound message becomes one `messages` row (unique provider_message_id);
- payments: each successful payment becomes one `payments` row (unique provider_payment_id);
  allocation to charges, receipts and recurring mandates are package 3 (hook);
- voice: the key-press result of an emergency call is passed to package 5 (hook).
A webhook delivered twice changes nothing the second time and still answers 200.

Signatures. Each provider has its own scheme, implemented by its real adapter (package 8)
and called from here; a request that fails it gets 401 and nothing is stored:
- WhatsApp (Meta): X-Hub-Signature-256 = "sha256=" + HMAC-SHA256(app secret, raw body);
  plus the GET handshake (hub.mode / hub.verify_token / hub.challenge);
- payments (Grow): Grow signs nothing, so the notify URL carries our secret key (?key=...),
  the update must carry the signed custom fields of the payment process we created, and the
  transaction is read back from Grow (app/adapters/grow_payments.py);
- voice (Twilio): X-Twilio-Signature = Base64(HMAC-SHA1(auth token, public URL + sorted form fields)).
In mock mode (development, tests) the generic check of package 2 still applies: when the
matching *_SECRET is set the body must carry a valid HMAC-SHA256 (X-Hub-Signature-256 /
X-Signature); with no secret, unsigned requests are accepted. In live mode a provider that
is not configured answers 503 and never accepts a request.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters._http import ProviderError
from app.adapters.base import InboundMessage, PaymentEvent, parse_unit_ref
from app.core import audit, hooks, scheduler
from app.core.auth import safe_equal
from app.core.config import get_settings
from app.core.db import begin_immediate, get_db
from app.core.models import (
    CommitteeMember,
    Conversation,
    CounterpartType,
    Message,
    MessageDirection,
    Outbox,
    Payment,
    PaymentMethod,
    PaymentSource,
    Person,
    Unit,
    UnitPerson,
    Vendor,
)
from app.core.phones import InvalidPhone, normalize_phone
from app.core.timeutil import local_today, utcnow

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


# ----------------------------------------------------------------------------
# Signature check
# ----------------------------------------------------------------------------
def verify_signature(secret: str, body: bytes, provided: str | None) -> bool:
    if not provided:
        return False
    provided = provided.strip()
    if provided.startswith("sha256="):
        provided = provided[7:]
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return safe_equal(expected, provided)


MAX_WEBHOOK_BYTES = 1024 * 1024


async def _raw_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="body too large")
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="body too large")
    return body


def _json_object(body: bytes) -> dict:
    try:
        payload = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="invalid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON object expected")
    return payload


def _generic_check(body: bytes, secret: str, provided: str | None) -> None:
    """Package 2's generic HMAC check; used only for the mock providers."""
    if secret:
        if not verify_signature(secret, body, provided):
            raise HTTPException(status_code=401, detail="invalid signature")
    elif not get_settings().is_mock:
        raise HTTPException(status_code=503, detail="webhook secret is not configured")


async def _read_verified_json(request: Request, secret: str, header: str) -> dict:
    body = await _raw_body(request)
    _generic_check(body, secret, request.headers.get(header))
    return _json_object(body)


def _headers(request: Request) -> dict[str, str]:
    return {key.lower(): value for key, value in request.headers.items()}


async def _form_fields(request: Request) -> dict[str, str] | None:
    """The fields of a form post (urlencoded or multipart); None for any other body."""
    content_type = request.headers.get("content-type", "").lower()
    if "application/x-www-form-urlencoded" not in content_type and "multipart/form-data" not in content_type:
        return None
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="invalid signature")


# ----------------------------------------------------------------------------
# WhatsApp
# ----------------------------------------------------------------------------
def _safe_phone(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except InvalidPhone:
        text = str(raw).strip()
        return text if text.startswith("+") else "+" + text.lstrip("+")


def get_or_create_conversation(db: Session, phone: str) -> Conversation:
    """One conversation per phone number. Identification here is minimal (who the
    number belongs to, and the building when there is exactly one); package 4's router
    owns the full logic and may update the row."""
    person = db.scalar(select(Person).where(Person.phone_e164 == phone))
    stmt = select(Conversation).where(Conversation.phone_e164 == phone)
    if person is not None:
        stmt = select(Conversation).where((Conversation.person_id == person.id) | (Conversation.phone_e164 == phone))
    conversation = db.scalars(stmt.order_by(Conversation.id)).first()
    if conversation is not None:
        if person is not None and conversation.person_id is None:
            conversation.person_id = person.id
        return conversation

    counterpart = CounterpartType.RESIDENT
    building_ids: set[int] = set()
    if person is not None:
        today = local_today()
        building_ids = set(db.scalars(
            select(Unit.building_id).join(UnitPerson, UnitPerson.unit_id == Unit.id)
            .where(UnitPerson.person_id == person.id,
                   (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))))
        if not building_ids:
            committee = set(db.scalars(select(CommitteeMember.building_id).where(CommitteeMember.person_id == person.id)))
            if committee:
                building_ids, counterpart = committee, CounterpartType.COMMITTEE
    elif db.scalar(select(Vendor.id).where(Vendor.phone_e164 == phone).limit(1)) is not None:
        counterpart = CounterpartType.VENDOR
    conversation = Conversation(
        person_id=person.id if person else None, phone_e164=phone, counterpart_type=counterpart,
        building_id=next(iter(building_ids)) if len(building_ids) == 1 else None, state_json={})
    db.add(conversation)
    db.flush()
    return conversation


def process_inbound_message(db: Session, inbound: InboundMessage) -> tuple[Message | None, bool]:
    """Store one inbound message. Returns (message, created). A provider_message_id seen
    before returns (existing, False) and nothing else happens."""
    existing = db.scalar(select(Message).where(Message.provider_message_id == inbound.provider_message_id))
    if existing is not None:
        return existing, False
    phone = _safe_phone(inbound.from_phone)
    try:
        with db.begin_nested():
            conversation = get_or_create_conversation(db, phone)
            message = Message(conversation_id=conversation.id, direction=MessageDirection.IN, body=inbound.text,
                              media_path=inbound.media_path, provider_message_id=inbound.provider_message_id,
                              sent_at=inbound.received_at, delivery_status="received")
            db.add(message)
            conversation.last_inbound_at = inbound.received_at
            db.flush()
    except IntegrityError:      # the same message arrived concurrently
        return db.scalar(select(Message).where(Message.provider_message_id == inbound.provider_message_id)), False
    for handler in list(hooks.inbound_message_handlers):
        handler(db, message, inbound)
    return message, True


def process_delivery_status(db: Session, provider_message_id: str, status: str) -> None:
    for model in (Message, Outbox):
        row = db.scalar(select(model).where(model.provider_message_id == provider_message_id))
        if row is not None:
            row.delivery_status = status[:20]


def process_whatsapp_payload(db: Session, payload: dict) -> dict:
    provider = factory.get_messaging()
    created = duplicates = 0
    for inbound in provider.parse_webhook(payload):
        _, was_created = process_inbound_message(db, inbound)
        created += was_created
        duplicates += not was_created
    parse_statuses = getattr(provider, "parse_statuses", None)
    if callable(parse_statuses):                      # the real adapter knows Meta's status format
        statuses = parse_statuses(payload)
    else:                                             # the mock's flat format
        statuses = [(str(st["provider_message_id"]), str(st["status"])) for st in payload.get("statuses") or []
                    if isinstance(st, dict) and st.get("provider_message_id") and st.get("status")]
    for provider_message_id, status in statuses:
        process_delivery_status(db, provider_message_id, status)
    return {"status": "ok", "received": created, "duplicates": duplicates, "statuses": len(statuses)}


@router.get("/whatsapp")
def whatsapp_verify(request: Request) -> Response:
    """Meta's subscription handshake: echo hub.challenge when hub.verify_token is ours."""
    token = get_settings().WHATSAPP_VERIFY_TOKEN
    query = request.query_params
    if (token and query.get("hub.mode") == "subscribe"
            and safe_equal(str(query.get("hub.verify_token") or ""), token)):
        return PlainTextResponse(str(query.get("hub.challenge") or ""))
    raise HTTPException(status_code=403, detail="verification failed")


@router.post("/whatsapp")
async def whatsapp_webhook(request: Request, db: Session = Depends(get_db)) -> dict:
    provider = factory.get_messaging()
    verify = getattr(provider, "verify_webhook", None)
    if callable(verify):
        body = await _raw_body(request)
        if not get_settings().WHATSAPP_APP_SECRET:
            raise HTTPException(status_code=503, detail="webhook secret is not configured")
        if not verify(_headers(request), body):
            raise _unauthorized()
        payload = _json_object(body)
    else:
        payload = await _read_verified_json(request, get_settings().WHATSAPP_APP_SECRET, "x-hub-signature-256")
    result = process_whatsapp_payload(db, payload)
    db.commit()
    return result


# ----------------------------------------------------------------------------
# Payments
# ----------------------------------------------------------------------------
class WebhookRejected(ValueError):
    pass


def process_payment_event(db: Session, event: PaymentEvent) -> tuple[Payment | None, bool]:
    """Record a payment event once. Returns (payment, created).

    succeeded -> one `payments` row (gross amount; the clearing fee in fee_agorot),
                 then hooks (package 3 allocates, issues the receipt, books the fee).
    failed / refunded -> no payment row; hooks get (event, None) once per event.
    """
    if event.status == "succeeded":
        existing = db.scalar(select(Payment).where(Payment.provider_payment_id == event.provider_payment_id))
        if existing is not None:
            return existing, False
    try:
        building_id, unit_id = parse_unit_ref(event.unit_ref)
    except ValueError as exc:
        raise WebhookRejected("bad unit_ref") from exc
    unit = db.get(Unit, unit_id)
    if unit is None or unit.building_id != building_id:
        raise WebhookRejected("unit_ref does not match a unit")
    if event.amount_agorot <= 0:
        raise WebhookRejected("amount must be positive")

    if event.status != "succeeded":
        if not scheduler.claim_in_session(db, "payment_event", f"payment_event:{event.provider_payment_id}:{event.status}"):
            return None, False
        audit.record(db, action=f"payment_{event.status}", entity="payments", building_id=building_id,
                     actor_name="provider:payments",
                     after={"provider_payment_id": event.provider_payment_id, "unit_id": unit_id,
                            "amount_agorot": event.amount_agorot, "method": event.method})
        for handler in list(hooks.payment_event_handlers):
            handler(db, event, None)
        return None, True

    payer_id = db.scalar(
        select(UnitPerson.person_id).where(UnitPerson.unit_id == unit_id, UnitPerson.is_payer.is_(True),
                                           UnitPerson.to_date.is_(None)).order_by(UnitPerson.id).limit(1))
    method = event.method if event.method in {m.value for m in PaymentMethod} else PaymentMethod.CARD.value
    try:
        with db.begin_nested(), audit.actor("provider:payments"):
            payment = Payment(building_id=building_id, unit_id=unit_id, payer_person_id=payer_id,
                              amount_agorot=event.amount_agorot, fee_agorot=event.fee_agorot, method=method,
                              provider_payment_id=event.provider_payment_id, received_at=utcnow(),
                              source=PaymentSource.WEBHOOK)
            db.add(payment)
            db.flush()
    except IntegrityError:      # the same event arrived concurrently
        return db.scalar(select(Payment).where(Payment.provider_payment_id == event.provider_payment_id)), False
    for handler in list(hooks.payment_event_handlers):
        handler(db, event, payment)
    return payment, True


def process_payment_payload(db: Session, payload: dict) -> dict:
    return _process_payment_payload(db, payload)[0]


def _process_payment_payload(db: Session, payload: dict) -> tuple[dict, PaymentEvent]:
    try:
        event = factory.get_payments().parse_webhook(payload)
    except (KeyError, ValueError, TypeError) as exc:
        raise WebhookRejected(f"malformed payment event: {exc}") from exc
    payment, created = process_payment_event(db, event)
    return ({"status": "ok", "created": created, "payment_id": payment.id if payment else None,
             "event_status": event.status}, event)


@router.post("/payments")
async def payments_webhook(request: Request, db: Session = Depends(get_db)) -> dict:
    provider = factory.get_payments()
    verify = getattr(provider, "verify_webhook", None)
    if callable(verify):
        body = await _raw_body(request)
        if not get_settings().PAYMENTS_WEBHOOK_SECRET:
            raise HTTPException(status_code=503, detail="webhook secret is not configured")
        if not verify(_headers(request), body, dict(request.query_params)):
            raise _unauthorized()
        try:
            payload = provider.decode_webhook(request.headers.get("content-type", ""), body, await _form_fields(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid body") from exc
    else:
        payload = await _read_verified_json(request, get_settings().PAYMENTS_WEBHOOK_SECRET, "x-signature")
    begin_immediate(db)     # package 3 numbers the receipt in this transaction (docs/wp3-handoff.md)
    try:
        result, event = _process_payment_payload(db, payload)
    except WebhookRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ProviderError as exc:          # the provider could not be asked to confirm: let it deliver again
        log.error("payments webhook: provider check failed: %s", exc)
        raise HTTPException(status_code=503, detail="provider unavailable") from exc
    db.commit()
    after = getattr(provider, "after_webhook", None)
    if callable(after):
        try:
            after(payload, event)
        except Exception:  # noqa: BLE001 - an acknowledgement to the provider; the payment is already recorded
            log.exception("payments webhook: the provider acknowledgement failed")
    return result


# ----------------------------------------------------------------------------
# Voice
# ----------------------------------------------------------------------------
def process_voice_result(db: Session, payload: dict) -> dict:
    if "to" not in payload and "call_id" not in payload:
        raise HTTPException(status_code=422, detail="call_id or to is required")
    result = {"call_id": payload.get("call_id"), "to": payload.get("to"),
              "answered": bool(payload.get("answered", False)), "digits": payload.get("digits")}
    if result["call_id"] and not scheduler.claim_in_session(db, "voice_result", f"voice_result:{result['call_id']}"):
        return {"status": "ok", "duplicate": True, "handled": 0}
    for handler in list(hooks.voice_result_handlers):
        handler(db, result)
    db.commit()
    return {"status": "ok", "duplicate": False, "handled": len(hooks.voice_result_handlers)}


@router.post("/voice")
async def voice_webhook(request: Request, db: Session = Depends(get_db)):
    """Result of an emergency call. Mock / generic body: {"call_id": str, "to": "+972...",
    "answered": bool, "digits": "1" | null}. The real adapter (Twilio) posts a signed form,
    decoded by the adapter into the same shape, and is answered with TwiML.
    Package 5 registers the handler that updates emergency_dispatches."""
    provider = factory.get_voice()
    verify = getattr(provider, "verify_webhook", None)
    if not callable(verify):
        payload = await _read_verified_json(request, get_settings().VOICE_WEBHOOK_SECRET, "x-signature")
        return process_voice_result(db, payload)
    await _raw_body(request)
    form = await _form_fields(request)
    if form is None:
        raise HTTPException(status_code=400, detail="form data expected")
    # the provider signed the PUBLIC url; behind the proxy request.url is the internal one
    url = get_settings().BASE_URL.rstrip("/") + request.url.path + (f"?{request.url.query}" if request.url.query else "")
    if not verify(_headers(request), url, form):
        raise _unauthorized()
    process_voice_result(db, provider.decode_webhook(form))
    content, media_type = provider.webhook_response()
    return Response(content, media_type=media_type)
