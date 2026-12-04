"""GrowPayments: the real PaymentProvider on Grow (Meshulam) "Light" server API (plan 5.1).
Loaded only with PROVIDER_MODE=live.

THE RULE THIS ADAPTER KEEPS (plan principle 1): the company never holds residents' money.
Every building has its OWN clearing account at Grow, settled to the building's bank account.
Its identifiers are stored in buildings.payment_provider_account_ref as "<userId>:<pageCode>".
There is deliberately no company-wide fallback account: a building without its own account
gets no payment link (ProviderError), and residents pay by bank transfer (plan obstacle 1).

Calls (multipart/form-data, as Grow's reference describes; answers are JSON
{"status": 1|0, "err": ..., "data": {...}}):

    create_payment_link  createPaymentProcess          -> hosted payment page URL
    charge_token         createTransactionWithToken    -> a standing monthly charge
    refund               refundTransaction
    parse_webhook        the server-to-server update Grow posts to notifyUrl (form fields
                         data[...]); app.core.webhooks hands it over already decoded
    after_webhook        approveTransaction (Grow asks for it after every page payment)

Webhook security. Grow's public documentation describes NO signature on the server-to-server
update (verified in the docs, December 2026). So three independent checks replace it:
  1. the notifyUrl we hand to Grow carries a secret key (PAYMENTS_WEBHOOK_SECRET); a call
     without it is refused with 401 (app.core.webhooks -> verify_webhook);
  2. the custom fields we attached to the payment process come back in the update and carry
     our own HMAC over (unit, amount, nonce): an update for another unit or another amount
     is refused;
  3. with GROW_VERIFY_CALLBACK=true (default) the transaction is read back from Grow
     (getTransactionInfo) before it is recorded.

NOT VERIFIED without an account (see 08-golive/runbook.md): the exact JSON of the answers
(Grow's reference shows none), the production host, whether a nonprofit house committee gets
an account at all, the real fee (the callback does not carry it; the fee recorded here is
computed from GROW_FEE_* settings and must be compared with the first settlement report).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.adapters import _http
from app.adapters._http import HttpTransport, ProviderError
from app.adapters.base import ChargeResult, PaymentEvent, PaymentLink, RefundResult, make_unit_ref
from app.core.auth import safe_equal
from app.core.config import get_settings

log = logging.getLogger(__name__)
PAID_STATUS_CODE = "2"                  # data[statusCode]: 2 = paid ("שולם")
BIT_TRANSACTION_TYPE = "6"              # data[transactionTypeId]: 1 card, 6 Bit, 13 Apple Pay, 14 Google Pay
_UNIT_REF = re.compile(r"^b(\d+)u(\d+)$")
_NO_SPECIAL = re.compile(r"[^0-9A-Za-z֐-׿ ]+")   # Grow: "no special characters in any parameter"
ID_PREFIX = "grow-"


def _ils(amount_agorot: int) -> str:
    return f"{amount_agorot // 100}.{amount_agorot % 100:02d}"


def _agorot(value: object) -> int:
    try:
        return int((Decimal(str(value).replace(",", "")) * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"bad amount {value!r}") from exc


def _plain(text: str, limit: int = 100) -> str:
    return re.sub(r"\s+", " ", _NO_SPECIAL.sub(" ", text or "")).strip()[:limit] or "תשלום"


def _local_phone(e164: str | None) -> str:
    digits = re.sub(r"\D", "", e164 or "")
    return "0" + digits[3:] if digits.startswith("972") else digits


def unit_field(building_id: int, unit_id: int) -> str:
    return f"b{building_id}u{unit_id}"


def sign_fields(unit_field_value: str, amount_agorot: int, nonce: str) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"grow|{unit_field_value}|{amount_agorot}|{nonce}".encode(), hashlib.sha256).hexdigest()[:32]


def estimated_fee(amount_agorot: int, method: str) -> int:
    """The clearing fee is not in Grow's update. Computed from settings (basis points + fixed)."""
    s = get_settings()
    bp = s.GROW_FEE_BP + (s.GROW_BIT_EXTRA_BP if method == "bit" else 0)
    return (amount_agorot * bp + 5_000) // 10_000 + s.GROW_FEE_FIXED_AGOROT


class GrowPayments:
    def __init__(self, transport: HttpTransport | None = None) -> None:
        self.transport = transport or _http.default_transport()

    # -- plumbing ------------------------------------------------------------------------
    def _call(self, endpoint: str, fields: dict[str, object]) -> dict:
        s = get_settings()
        if s.GROW_API_KEY:
            fields = {**fields, "apiKey": s.GROW_API_KEY}
        body, headers = _http.multipart_body(fields)
        response = self.transport.request("POST", f"{s.GROW_API_BASE.rstrip('/')}/{endpoint}", headers=headers, body=body)
        data = response.json()
        if not response.ok or not isinstance(data, dict):
            raise ProviderError(f"Grow {endpoint}: HTTP {response.status}", status=response.status)
        return data

    @staticmethod
    def _ok(data: dict) -> bool:
        return str(data.get("status")) == "1"

    @staticmethod
    def _err(data: dict) -> tuple[str, str]:
        err = data.get("err")
        if isinstance(err, dict):
            return str(err.get("id") or err.get("code") or "error"), str(err.get("message") or "")[:300]
        return "error", str(err or "")[:300]

    @staticmethod
    def _account(building_id: int) -> tuple[str, str]:
        """(userId, pageCode) of the building's own clearing account."""
        from app.core import db
        from app.core.models import Building

        with db.session_scope() as session:
            ref = session.scalar(select(Building.payment_provider_account_ref).where(Building.id == building_id))
        user_id, _, page_code = (ref or "").partition(":")
        if not user_id.strip() or not page_code.strip():
            raise ProviderError(f"building {building_id} has no clearing account of its own "
                                "(buildings.payment_provider_account_ref = '<userId>:<pageCode>'); "
                                "residents' money is never cleared through a company account")
        return user_id.strip(), page_code.strip()

    @staticmethod
    def _payer(unit_id: int | None = None, token: str | None = None) -> tuple[str, str]:
        """(full name, local mobile number) Grow requires on every charge."""
        from app.core import db
        from app.core.models import Person, RecurringMandate, UnitPerson

        with db.session_scope() as session:
            person = None
            if token is not None:
                person = session.scalar(select(Person).join(RecurringMandate, RecurringMandate.person_id == Person.id)
                                        .where(RecurringMandate.provider_token == token).limit(1))
            if person is None and unit_id is not None:
                person = session.scalar(
                    select(Person).join(UnitPerson, UnitPerson.person_id == Person.id)
                    .where(UnitPerson.unit_id == unit_id, UnitPerson.to_date.is_(None))
                    .order_by(UnitPerson.is_payer.desc(), UnitPerson.id).limit(1))
            if person is None:
                raise ProviderError("no payer is registered for this charge")
            name = _plain(person.full_name, 60)
            if len(name.split()) < 2:                   # Grow: "must include at least two names"
                name = f"{name} דייר"
            return name, _local_phone(person.phone_e164)

    # -- interface -----------------------------------------------------------------------
    def create_payment_link(self, building_id: int, unit_id: int, amount_agorot: int,
                            description: str, allow_recurring: bool) -> PaymentLink:
        if amount_agorot <= 0:
            raise ValueError("amount_agorot must be positive")
        s = get_settings()
        if not s.PAYMENTS_WEBHOOK_SECRET:
            raise ProviderError("PAYMENTS_WEBHOOK_SECRET is required: it protects the payments webhook")
        user_id, page_code = self._account(building_id)
        name, phone = self._payer(unit_id=unit_id)
        nonce = secrets.token_hex(8)
        ref = unit_field(building_id, unit_id)
        base = s.BASE_URL.rstrip("/")
        fields: dict[str, object] = {
            "pageCode": page_code, "userId": user_id, "sum": _ils(amount_agorot), "description": _plain(description),
            "successUrl": f"{base}/pay/thanks", "cancelUrl": f"{base}/pay/cancelled",
            "notifyUrl": f"{base}/webhooks/payments?key={s.PAYMENTS_WEBHOOK_SECRET}",
            "pageField[fullName]": name, "pageField[phone]": phone,
            "cField1": ref, "cField2": nonce, "cField3": sign_fields(ref, amount_agorot, nonce),
        }
        if allow_recurring and s.GROW_OFFER_STANDING_CHARGE:
            fields["saveCardToken"] = 1
        data = self._call("createPaymentProcess", fields)
        payload = data.get("data") or {}
        if not self._ok(data) or not payload.get("url"):
            code, message = self._err(data)
            raise ProviderError(f"Grow createPaymentProcess refused: {message}", status=200, code=code)
        return PaymentLink(id=str(payload.get("processId") or nonce), url=str(payload["url"]), amount_agorot=amount_agorot)

    def charge_token(self, building_id: int, token: str, amount_agorot: int,
                     idempotency_key: str) -> ChargeResult:
        previous = _load_result(idempotency_key)
        if previous is not None:
            return previous
        user_id, _page = self._account(building_id)
        name, phone = self._payer(token=token)
        unique = int(hashlib.sha256(idempotency_key.encode()).hexdigest()[:13], 16)     # stable, < 2**52
        data = self._call("createTransactionWithToken", {
            "userId": user_id, "cardToken": token, "sum": _ils(amount_agorot), "paymentType": 2,
            "description": _plain("חיוב חודשי קבוע דמי ועד בית"), "pageField[fullName]": name, "pageField[phone]": phone,
            "transactionUniqueIdentifier": unique,
        })
        payload = data.get("data") or {}
        paid = self._ok(data) and str(payload.get("statusCode", PAID_STATUS_CODE)) == PAID_STATUS_CODE \
            and payload.get("transactionId")
        if paid:
            result = ChargeResult(success=True, provider_payment_id=payment_id(payload),
                                  fee_agorot=estimated_fee(amount_agorot, "card"))
        else:
            result = ChargeResult(success=False, provider_payment_id=None, error_code=self._err(data)[0] or "declined")
        _store_result(idempotency_key, result)
        return result

    def refund(self, provider_payment_id: str, amount_agorot: int) -> RefundResult:
        if amount_agorot <= 0:
            return RefundResult(success=False, provider_refund_id=None, error_code="invalid_amount")
        from app.core import db
        from app.core.models import Payment

        try:
            transaction_id, transaction_token = split_payment_id(provider_payment_id)
        except ValueError:
            return RefundResult(success=False, provider_refund_id=None, error_code="unknown_payment")
        with db.session_scope() as session:
            building_id = session.scalar(select(Payment.building_id).where(Payment.provider_payment_id == provider_payment_id))
        if building_id is None:
            return RefundResult(success=False, provider_refund_id=None, error_code="unknown_payment")
        user_id, page_code = self._account(building_id)
        data = self._call("refundTransaction", {"transactionId": transaction_id, "transactionToken": transaction_token,
                                                "refundSum": _ils(amount_agorot), "userId": user_id, "pageCode": page_code})
        if not self._ok(data):
            return RefundResult(success=False, provider_refund_id=None, error_code=self._err(data)[0])
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        return RefundResult(success=True, provider_refund_id=str(payload.get("transactionId") or f"refund-of-{transaction_id}"))

    def parse_webhook(self, payload: dict) -> PaymentEvent:
        """`payload` is Grow's update, decoded: {"status": "1", "err": "", "data": {...}}."""
        data = payload["data"]
        if not isinstance(data, dict):
            raise ValueError("data is missing")
        custom = data.get("customFields") or {}
        ref, nonce, signature = str(custom.get("cField1", "")), str(custom.get("cField2", "")), str(custom.get("cField3", ""))
        match = _UNIT_REF.match(ref)
        if not match:
            raise ValueError("the update does not carry our unit reference")
        amount = _agorot(data["sum"])
        if not safe_equal(signature, sign_fields(ref, amount, nonce)):
            raise ValueError("the unit / amount of the update does not match the payment process we created")
        method = "bit" if str(data.get("transactionTypeId")) == BIT_TRANSACTION_TYPE else "card"
        paid = str(payload.get("status")) == "1" and str(data.get("statusCode")) == PAID_STATUS_CODE
        if paid and get_settings().GROW_VERIFY_CALLBACK:
            self._confirm(int(match.group(1)), data, amount)
        return PaymentEvent(
            provider_payment_id=payment_id(data), unit_ref=make_unit_ref(int(match.group(1)), int(match.group(2))),
            amount_agorot=amount, fee_agorot=estimated_fee(amount, method) if paid else 0, method=method,
            token=str(data["cardToken"]) if data.get("cardToken") else None,
            status="succeeded" if paid else "failed")

    def _confirm(self, building_id: int, data: dict, amount_agorot: int) -> None:
        """Read the transaction back from Grow; refuse an update Grow does not know."""
        _user_id, page_code = self._account(building_id)
        info = self._call("getTransactionInfo", {"pageCode": page_code, "transactionId": data["transactionId"],
                                                 "transactionToken": data["transactionToken"]})
        if not self._ok(info):
            raise ValueError("Grow does not confirm this transaction")
        details = info.get("data") if isinstance(info.get("data"), dict) else {}
        if details.get("sum") not in (None, "") and _agorot(details["sum"]) != amount_agorot:
            raise ValueError("Grow reports a different amount for this transaction")

    # -- hooks used by app.core.webhooks ---------------------------------------------------
    def verify_webhook(self, headers: dict[str, str], body: bytes, query: dict[str, str] | None = None) -> bool:
        secret = get_settings().PAYMENTS_WEBHOOK_SECRET
        provided = str((query or {}).get("key") or "")
        return bool(secret) and safe_equal(provided, secret)

    @staticmethod
    def decode_webhook(content_type: str, body: bytes, form: dict[str, str] | None) -> dict:
        if form is not None:
            return _http.nest_form(form)
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("object expected")
        return payload

    def after_webhook(self, payload: dict, event: PaymentEvent) -> None:
        """approveTransaction: tells Grow the update arrived. Best effort: Grow's reference says the
        payment stands also when this call is skipped or fails."""
        if event.status != "succeeded":
            return
        data = dict(payload.get("data") or {})
        building_id = int(event.unit_ref.split(":")[0])
        _user_id, page_code = self._account(building_id)
        fields = {k: v for k, v in data.items() if isinstance(v, (str, int, float)) and k not in ("cardToken", "status")}
        fields["pageCode"] = page_code
        result = self._call("approveTransaction", fields)
        if not self._ok(result):
            log.warning("Grow approveTransaction was not accepted: %s", self._err(result)[1])


def payment_id(data: dict) -> str:
    return f"{ID_PREFIX}{data['transactionId']}-{data.get('transactionToken', '')}"[:100]


def split_payment_id(provider_payment_id: str) -> tuple[str, str]:
    if not provider_payment_id.startswith(ID_PREFIX):
        raise ValueError("not a Grow payment id")
    transaction_id, _, token = provider_payment_id[len(ID_PREFIX):].partition("-")
    if not transaction_id or not token:
        raise ValueError("not a Grow payment id")
    return transaction_id, token


# ---- idempotency ledger for token charges (the `jobs` table, as for webhooks: docs/changes.md #12) ----
_LEDGER = "grow_charge"


def _load_result(idempotency_key: str) -> ChargeResult | None:
    from app.core import db
    from app.core.models import Job

    with db.session_scope() as session:
        row = session.scalar(select(Job).where(Job.run_key == f"{_LEDGER}:{idempotency_key}"))
        if row is None or not row.error:
            return None
        try:
            return ChargeResult(**json.loads(row.error))
        except (TypeError, ValueError):
            return None


def _store_result(idempotency_key: str, result: ChargeResult) -> None:
    from app.core import db
    from app.core.models import Job, JobStatus
    from app.core.timeutil import utcnow

    try:
        with db.session_scope() as session:
            session.add(Job(name=_LEDGER, run_key=f"{_LEDGER}:{idempotency_key}", status=JobStatus.DONE,
                            started_at=utcnow(), finished_at=utcnow(), error=json.dumps(result.__dict__)))
    except Exception:  # noqa: BLE001 - the charge itself happened; Grow's unique identifier still guards a repeat
        log.exception("could not store the result of token charge %s", idempotency_key)
