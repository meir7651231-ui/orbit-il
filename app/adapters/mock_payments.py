"""MockPayments: local payment links and deterministic failure scenarios.

- create_payment_link() returns {BASE_URL}/mock/pay/<id>; opening the link fires the
  payments webhook (see app/main.py).
- Any amount whose agorot part is 13 (e.g. 350.13 NIS) is DECLINED, in links and in
  token charges.
- Fees imitate the plan's figures: 1.4% + 1.20 NIS for card, +0.3% for Bit. The
  building bears the fee (the payment is recorded gross, the fee as an expense).
State is kept in var/mock_payments.json so links survive a server restart.
"""
from __future__ import annotations

import uuid

from app.adapters import _state
from app.adapters.base import ChargeResult, PaymentEvent, PaymentLink, RefundResult, make_unit_ref
from app.core.config import get_settings

STATE_FILE = "mock_payments.json"


def is_declined_amount(amount_agorot: int) -> bool:
    return amount_agorot % 100 == 13


def mock_fee(amount_agorot: int, method: str = "card") -> int:
    pct = 0.017 if method == "bit" else 0.014
    return round(amount_agorot * pct) + 120


class MockPayments:
    def _load(self) -> dict:
        data = _state.load(STATE_FILE, {})
        for key in ("links", "charges", "refunds"):
            data.setdefault(key, {})
        return data

    # -- interface -------------------------------------------------------------
    def create_payment_link(self, building_id: int, unit_id: int, amount_agorot: int,
                            description: str, allow_recurring: bool) -> PaymentLink:
        if amount_agorot <= 0:
            raise ValueError("amount_agorot must be positive")
        link_id = uuid.uuid4().hex[:12]
        with _state.lock():
            data = self._load()
            data["links"][link_id] = {
                "building_id": building_id, "unit_id": unit_id, "amount_agorot": amount_agorot,
                "description": description, "allow_recurring": allow_recurring, "status": "open",
            }
            _state.save(STATE_FILE, data)
        url = f"{get_settings().BASE_URL.rstrip('/')}/mock/pay/{link_id}"
        return PaymentLink(id=link_id, url=url, amount_agorot=amount_agorot)

    def charge_token(self, building_id: int, token: str, amount_agorot: int,
                     idempotency_key: str) -> ChargeResult:
        with _state.lock():
            data = self._load()
            previous = data["charges"].get(idempotency_key)
            if previous:
                return ChargeResult(**previous)
            if is_declined_amount(amount_agorot) or not token.startswith("mocktok_"):
                result = ChargeResult(success=False, provider_payment_id=None, error_code="declined")
            else:
                result = ChargeResult(success=True, provider_payment_id=f"mockchg_{uuid.uuid4().hex[:12]}",
                                      fee_agorot=mock_fee(amount_agorot))
            data["charges"][idempotency_key] = result.__dict__
            _state.save(STATE_FILE, data)
        return result

    def refund(self, provider_payment_id: str, amount_agorot: int) -> RefundResult:
        if amount_agorot <= 0:
            return RefundResult(success=False, provider_refund_id=None, error_code="invalid_amount")
        refund_id = f"mockref_{uuid.uuid4().hex[:12]}"
        with _state.lock():
            data = self._load()
            data["refunds"][refund_id] = {"provider_payment_id": provider_payment_id, "amount_agorot": amount_agorot}
            _state.save(STATE_FILE, data)
        return RefundResult(success=True, provider_refund_id=refund_id)

    def parse_webhook(self, payload: dict) -> PaymentEvent:
        """Mock webhook format: the PaymentEvent fields as a flat JSON object."""
        return PaymentEvent(
            provider_payment_id=str(payload["provider_payment_id"]),
            unit_ref=str(payload["unit_ref"]),
            amount_agorot=int(payload["amount_agorot"]),
            fee_agorot=int(payload.get("fee_agorot", 0)),
            method=str(payload.get("method", "card")),
            token=payload.get("token"),
            status=str(payload.get("status", "succeeded")),
        )

    # -- mock-only helpers (used by GET /mock/pay/{id}) --------------------------
    def get_link(self, link_id: str) -> dict | None:
        return self._load()["links"].get(link_id)

    def build_webhook_payload(self, link_id: str, method: str = "card", recurring: bool = False) -> dict | None:
        """Simulate the payer completing the hosted page; returns the webhook body."""
        with _state.lock():
            data = self._load()
            link = data["links"].get(link_id)
            if link is None:
                return None
            amount = link["amount_agorot"]
            declined = is_declined_amount(amount)
            token = None
            if not declined and recurring and link.get("allow_recurring"):
                token = link.get("token") or f"mocktok_{uuid.uuid4().hex[:12]}"
                link["token"] = token
            link["status"] = "declined" if declined else "paid"
            _state.save(STATE_FILE, data)
        return {
            "provider_payment_id": f"mockpay_{link_id}",
            "unit_ref": make_unit_ref(link["building_id"], link["unit_id"]),
            "amount_agorot": amount,
            "fee_agorot": 0 if declined else mock_fee(amount, method),
            "method": method if method in ("card", "bit") else "card",
            "token": token,
            "status": "failed" if declined else "succeeded",
        }
