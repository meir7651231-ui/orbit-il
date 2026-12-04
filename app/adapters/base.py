"""The five provider interfaces. BINDING CONTRACT: copied from section 5.2 of
00-master-plan.md. Do not change a signature without updating the plan and
docs/changes.md. Real implementations arrive in packages 4 and 8; mocks live next
to this file and are selected by PROVIDER_MODE (see factory.py).

ADDITION (package 10, docs/changes.md): two more interfaces at the end of the file,
InboundEmailProvider and WeatherWarningProvider. The five of the plan are unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable


# ----------------------------------------------------------------------------
# Value objects
# ----------------------------------------------------------------------------
@dataclass
class InboundMessage:
    from_phone: str
    text: str
    media_path: str | None
    provider_message_id: str
    received_at: datetime


@dataclass
class PaymentLink:
    id: str
    url: str
    amount_agorot: int
    expires_at: datetime | None = None


@dataclass
class ChargeResult:
    success: bool
    provider_payment_id: str | None
    fee_agorot: int = 0
    error_code: str | None = None      # e.g. "declined"


@dataclass
class RefundResult:
    success: bool
    provider_refund_id: str | None
    error_code: str | None = None


@dataclass
class PaymentEvent:
    provider_payment_id: str
    unit_ref: str                      # "<building_id>:<unit_id>", see make_unit_ref()
    amount_agorot: int
    fee_agorot: int
    method: str                        # card | bit
    token: str | None
    status: str                        # succeeded | failed | refunded


@dataclass
class InvoiceCustomer:
    name: str
    address: str = ""
    tax_id: str | None = None
    email: str | None = None
    phone: str | None = None


@dataclass
class InvoiceLine:
    description: str
    quantity: float
    unit_price_agorot: int             # price per unit INCLUDING VAT
    vat_rate_pct: float = 18.0


@dataclass
class IssuedDoc:
    provider_doc_id: str
    number: int
    pdf_path: str                      # storage key (app.core.files)
    total_agorot: int                  # including VAT
    vat_agorot: int


@dataclass
class CallResult:
    answered: bool
    digits: str | None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMTurn:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    confident: bool = True


def make_unit_ref(building_id: int, unit_id: int) -> str:
    return f"{building_id}:{unit_id}"


def parse_unit_ref(unit_ref: str) -> tuple[int, int]:
    building_id, unit_id = unit_ref.split(":", 1)
    return int(building_id), int(unit_id)


# ----------------------------------------------------------------------------
# Interfaces (exactly as in plan 5.2)
# ----------------------------------------------------------------------------
@runtime_checkable
class MessagingProvider(Protocol):
    def send_text(self, to: str, body: str) -> str: ...            # returns provider_message_id
    def send_template(self, to: str, template: str, params: dict) -> str: ...
    def send_document(self, to: str, file_path: str, caption: str) -> str: ...
    def parse_webhook(self, payload: dict) -> list[InboundMessage]: ...
    # InboundMessage: from_phone, text, media_path|None, provider_message_id, received_at


@runtime_checkable
class PaymentProvider(Protocol):
    def create_payment_link(self, building_id: int, unit_id: int, amount_agorot: int,
                            description: str, allow_recurring: bool) -> PaymentLink: ...
    def charge_token(self, building_id: int, token: str, amount_agorot: int,
                     idempotency_key: str) -> ChargeResult: ...
    def refund(self, provider_payment_id: str, amount_agorot: int) -> RefundResult: ...
    def parse_webhook(self, payload: dict) -> PaymentEvent: ...
    # PaymentEvent: provider_payment_id, unit_ref, amount_agorot, fee_agorot, method, token|None, status


@runtime_checkable
class InvoiceProvider(Protocol):          # tax invoices from the company to the committee only
    def issue_tax_invoice(self, customer: InvoiceCustomer, lines: list[InvoiceLine]) -> IssuedDoc: ...


@runtime_checkable
class VoiceProvider(Protocol):
    def call_and_collect(self, to: str, audio_key: str, timeout_sec: int) -> CallResult: ...
    # CallResult: answered: bool, digits: str|None


@runtime_checkable
class LLMProvider(Protocol):
    def run_turn(self, system: str, history: list[dict], tools: list[dict]) -> LLMTurn: ...
    # LLMTurn: text|None, tool_calls: list[ToolCall], confident: bool


# ----------------------------------------------------------------------------
# ADDITIONS by package 10 (not in plan 5.2; docs/changes.md, docs/wp10-handoff.md)
# ----------------------------------------------------------------------------
@dataclass
class EmailAttachment:
    filename: str
    content_type: str
    data: bytes


@dataclass
class InboundEmail:
    provider_message_id: str           # the Message-Id header; the provider's own id when there is none
    recipient: str                     # the envelope recipient: <token>@<INBOUND_EMAIL_DOMAIN>
    envelope_sender: str               # SMTP MAIL FROM (may differ from the From header)
    from_header: str                   # the From header as written, e.g. 'Name <a@b.co.il>'
    subject: str
    text: str
    received_at: datetime
    attachments: list[EmailAttachment] = field(default_factory=list)
    spf: str | None = None             # "pass" | "fail" | ... | None when the provider did not say
    dkim: str | None = None            # "pass" | "fail" | ... | None when the provider did not say
    headers: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class WeatherWarningItem:
    external_id: str                   # stable for the same published item
    hazard: str                        # flood | storm | wind | snow | heat | cold | other
    level: str                         # yellow | orange | red
    advance: bool                      # True: an early notice ("התראה מוקדמת"); False: a warning in force
    title: str
    text: str
    areas_text: str                    # the part of the text that names the areas, as published
    starts_at: datetime | None
    ends_at: datetime | None
    published_at: datetime | None


@runtime_checkable
class InboundEmailProvider(Protocol):
    def parse_webhook(self, fields: dict, attachments: list[EmailAttachment]) -> InboundEmail: ...
    # fields: the decoded body of the provider's POST; attachments: the files that came with it


@runtime_checkable
class WeatherWarningProvider(Protocol):
    def fetch_warnings(self) -> list[WeatherWarningItem]: ...
