"""ONE contract suite for the five provider interfaces (plan 5.2), run on BOTH implementations:
the mock, and the real adapter fed with the fixture answers (tests/adapters/fixtures, no
network). Every test below is written against the interface only and must pass for both;
what differs between the two (the wire format of a webhook, how a voice answer arrives) is
hidden behind the small `Rig` of each implementation.

Collected by pytest through `python_files` in pyproject.toml.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pypdf
import pytest

from app.adapters import base, factory
from app.adapters._http import HttpResponse
from app.adapters.anthropic_llm import AnthropicLLM
from app.adapters.grow_payments import GrowPayments
from app.adapters.mock_invoices import MockInvoices
from app.adapters.mock_llm import MockLLM
from app.adapters.mock_messaging import MockMessaging
from app.adapters.mock_payments import MockPayments
from app.adapters.mock_voice import MockVoice
from app.adapters.morning_invoices import MorningInvoices
from app.adapters.twilio_voice import TwilioVoice, signature
from app.adapters.whatsapp_cloud import WhatsAppCloudMessaging
from app.core import files, hooks

from .conftest import LIVE_ENV, ReplayTransport, fixture

IMPLEMENTATIONS = ("mock", "real")
PDF_BYTES = b"%PDF-1.4 fixture invoice\n%%EOF\n"


@pytest.fixture(params=IMPLEMENTATIONS)
def impl(request, live_env) -> str:
    return request.param


# ---------------------------------------------------------------------------------------------
# Messaging
# ---------------------------------------------------------------------------------------------
@dataclass
class MessagingRig:
    provider: Any

    def inbound_payload(self, phone: str, text: str, message_id: str, at: datetime) -> dict:
        raise NotImplementedError


class MockMessagingRig(MessagingRig):
    def inbound_payload(self, phone, text, message_id, at):
        return {"messages": [{"from_phone": phone, "text": text, "media_path": None, "provider_message_id": message_id,
                              "received_at": at.isoformat()}]}


class RealMessagingRig(MessagingRig):
    def inbound_payload(self, phone, text, message_id, at):
        payload = fixture("whatsapp/webhook_text.json")["payload"]
        message = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        message.update({"from": phone.lstrip("+"), "id": message_id, "timestamp": str(int(at.timestamp()))})
        message["text"]["body"] = text
        return payload


def messaging_rig(impl: str) -> MessagingRig:
    if impl == "mock":
        return MockMessagingRig(MockMessaging())
    transport = ReplayTransport([("POST", "/messages", "whatsapp/send_ok.json"), ("POST", "/media", "whatsapp/media_upload_ok.json")])
    return RealMessagingRig(WhatsAppCloudMessaging(transport))


def test_messaging_satisfies_the_interface_and_every_send_returns_an_id(impl, db):
    rig = messaging_rig(impl)
    assert isinstance(rig.provider, base.MessagingProvider)
    key = files.get_storage().save("contract/receipt.pdf", PDF_BYTES)
    ids = [rig.provider.send_text("+972501234567", "שלום"),
           rig.provider.send_template("+972501234567", "owner_alert", {"alert": "בדיקה", "kind": "test", "text": "התראה: בדיקה"}),
           rig.provider.send_document("+972501234567", key, "קבלה מספר 1")]
    assert all(isinstance(i, str) and i for i in ids)


def test_messaging_parses_an_inbound_text_message_the_same_way(impl):
    rig = messaging_rig(impl)
    at = datetime(2027, 1, 5, 8, 30, tzinfo=UTC)
    [message] = rig.provider.parse_webhook(rig.inbound_payload("+972501234567", "יש נזילה בלובי", "contract-msg-1", at))
    assert isinstance(message, base.InboundMessage)
    assert (message.from_phone, message.text, message.media_path, message.provider_message_id) == \
        ("+972501234567", "יש נזילה בלובי", None, "contract-msg-1")
    assert message.received_at == at and message.received_at.tzinfo is not None
    assert rig.provider.parse_webhook({}) == [], "a payload with no message is not an error"


def test_messaging_inbound_goes_through_the_webhook_once(impl, client, db):
    """The same message delivered twice is stored once, whichever provider is plugged in."""
    from sqlalchemy import func, select

    from app.core import models as m
    from app.core import webhooks

    rig = messaging_rig(impl)
    factory.override("messaging", rig.provider)
    payload = rig.inbound_payload("+972559990000", "שלום", "contract-msg-2", datetime(2027, 1, 5, 8, 30, tzinfo=UTC))
    first = webhooks.process_whatsapp_payload(db, payload)
    db.commit()
    second = webhooks.process_whatsapp_payload(db, payload)
    db.commit()
    assert (first["received"], second["received"], second["duplicates"]) == (1, 0, 1)
    inbound = db.scalar(select(func.count()).select_from(m.Message).where(m.Message.direction == m.MessageDirection.IN))
    assert inbound == 1


# ---------------------------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------------------------
@dataclass
class PaymentsRig:
    provider: Any
    transport: ReplayTransport | None = None
    good_token: str = ""

    def paid_payload(self, link: base.PaymentLink, building_id: int, unit_id: int, *, paid: bool = True) -> dict:
        raise NotImplementedError


class MockPaymentsRig(PaymentsRig):
    def paid_payload(self, link, building_id, unit_id, *, paid=True):
        payload = self.provider.build_webhook_payload(link.id, "card")
        if not paid:
            payload.update(status="failed", fee_agorot=0)
        return payload


class RealPaymentsRig(PaymentsRig):
    def paid_payload(self, link, building_id, unit_id, *, paid=True):
        from app.adapters._http import nest_form

        sent = self.transport.to("createPaymentProcess")[-1].text      # the custom fields we attached to the process

        def field(name: str) -> str:
            return sent.split(f'name="{name}"\r\n\r\n')[1].split("\r\n")[0]

        form = dict(fixture("grow/callback_paid.json")["form"])
        form["data[sum]"] = f"{link.amount_agorot / 100:.2f}"
        for name in ("cField1", "cField2", "cField3"):
            form[f"data[customFields][{name}]"] = field(name)
        if not paid:
            form.update({"status": "0", "data[statusCode]": "3", "data[status]": "נכשל"})
        return nest_form(form)


def payments_rig(impl: str) -> PaymentsRig:
    if impl == "mock":
        return MockPaymentsRig(MockPayments(), good_token="mocktok_contract")
    transport = ReplayTransport([
        ("POST", "createPaymentProcess", "grow/create_payment_process_ok.json"),
        ("POST", "getTransactionInfo", "grow/get_transaction_info_ok.json"),
        ("POST", "createTransactionWithToken", "grow/token_charge_ok.json"),
        ("POST", "refundTransaction", "grow/refund_ok.json"),
        ("POST", "approveTransaction", "grow/approve_ok.json"),
    ])
    return RealPaymentsRig(GrowPayments(transport), transport, good_token="tok-fixture-1")


def test_payments_link_and_successful_payment_event(impl, building):
    rig = payments_rig(impl)
    assert isinstance(rig.provider, base.PaymentProvider)
    b, unit = building["building"], building["unit"]
    link = rig.provider.create_payment_link(b.id, unit.id, 35_000, "תשלום לבית המשותף הדקל 12, דירה 7", True)
    assert isinstance(link, base.PaymentLink) and link.id and link.amount_agorot == 35_000
    assert link.url.startswith(("http://", "https://"))
    event = rig.provider.parse_webhook(rig.paid_payload(link, b.id, unit.id))
    assert isinstance(event, base.PaymentEvent)
    assert (event.unit_ref, event.amount_agorot, event.method, event.status) == (f"{b.id}:{unit.id}", 35_000, "card", "succeeded")
    assert event.provider_payment_id and 0 < event.fee_agorot < 35_000 and event.token is None
    assert event.fee_agorot == 35_000 * 14 // 1000 + 120, "1.4% + 1.20 NIS, the plan's figures, in both implementations"
    with pytest.raises(ValueError):
        rig.provider.create_payment_link(b.id, unit.id, 0, "x", False)


def test_payments_failed_payment_event(impl, building):
    rig = payments_rig(impl)
    b, unit = building["building"], building["unit"]
    link = rig.provider.create_payment_link(b.id, unit.id, 35_000, "תשלום", False)
    event = rig.provider.parse_webhook(rig.paid_payload(link, b.id, unit.id, paid=False))
    assert (event.status, event.unit_ref, event.amount_agorot, event.fee_agorot) == ("failed", f"{b.id}:{unit.id}", 35_000, 0)


def test_payments_malformed_event_is_rejected_with_a_plain_error(impl):
    rig = payments_rig(impl)
    with pytest.raises((KeyError, ValueError, TypeError)):
        rig.provider.parse_webhook({"nothing": "useful"})


def test_payments_token_charge_is_idempotent_and_refund_works(impl, building):
    rig = payments_rig(impl)
    b = building["building"]
    first = rig.provider.charge_token(b.id, rig.good_token, 35_000, "contract-charge-1")
    again = rig.provider.charge_token(b.id, rig.good_token, 35_000, "contract-charge-1")
    assert isinstance(first, base.ChargeResult) and first.success and first.provider_payment_id and first.fee_agorot > 0
    assert again.provider_payment_id == first.provider_payment_id, "the same idempotency key never charges twice"
    if rig.transport is not None:
        assert len(rig.transport.to("createTransactionWithToken")) == 1, "the second call did not reach the provider"
    bad = rig.provider.refund(first.provider_payment_id, 0)
    assert isinstance(bad, base.RefundResult) and not bad.success and bad.error_code == "invalid_amount"


def test_payments_declined_token_charge(impl, building):
    rig = payments_rig(impl)
    if rig.transport is not None:
        rig.transport.routes.insert(0, ("POST", "createTransactionWithToken", "grow/token_charge_declined.json"))
    declined = rig.provider.charge_token(building["building"].id, rig.good_token, 35_013, "contract-charge-declined")
    assert (declined.success, declined.provider_payment_id) == (False, None) and declined.error_code


# ---------------------------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------------------------
def invoices_provider(impl: str):
    if impl == "mock":
        return MockInvoices()
    transport = ReplayTransport([
        ("POST", "/account/token", "morning/token_ok.json"), ("POST", "/documents", "morning/document_ok.json"),
        ("GET", "files.greeninvoice.co.il", HttpResponse(200, {"content-type": "application/pdf"}, PDF_BYTES))])
    return MorningInvoices(transport)


def test_invoices_issue_a_numbered_tax_invoice_with_vat_split(impl, db):
    provider = invoices_provider(impl)
    assert isinstance(provider, base.InvoiceProvider)
    customer = base.InvoiceCustomer(name="נציגות הבית המשותף הדקל 12", address="הדקל 12, חולון")
    doc = provider.issue_tax_invoice(customer, [base.InvoiceLine("דמי ניהול 2027-01, 24 דירות", 1, 93_600)])
    assert isinstance(doc, base.IssuedDoc) and doc.provider_doc_id and isinstance(doc.number, int) and doc.number > 0
    assert (doc.total_agorot, doc.vat_agorot) == (93_600, round(93_600 * 18 / 118))
    assert doc.pdf_path and files.get_storage().exists(doc.pdf_path)
    assert files.get_storage().read(doc.pdf_path).startswith(b"%PDF")
    if impl == "mock":
        assert "חשבונית" in pypdf.PdfReader(io.BytesIO(files.get_storage().read(doc.pdf_path))).pages[0].extract_text()
    with pytest.raises(ValueError):
        provider.issue_tax_invoice(customer, [])


# ---------------------------------------------------------------------------------------------
# Voice
# ---------------------------------------------------------------------------------------------
def test_voice_a_vendor_who_presses_1_is_known_to_have_accepted(impl, client, db):
    """Mock: the answer comes back from the call itself. Twilio: the call returns at once and
    the answer arrives at POST /webhooks/voice. Either way the registered voice-result logic
    ends up with: answered, digits "1", for that phone number."""
    to = "+972521111111"
    seen: list[dict] = []
    hooks.voice_result_handlers.append(lambda _db, result: seen.append(result))
    if impl == "mock":
        provider = MockVoice()
        result = provider.call_and_collect(to, "emergency_he", 30)
    else:
        transport = ReplayTransport([("POST", "/Calls.json", "twilio/create_call_ok.json")])
        provider = TwilioVoice(transport, background=False)
        factory.override("voice", provider)
        result = provider.call_and_collect(to, "emergency_he", 30)
        assert provider.started[-1]["sid"], "the call was created"
        form = fixture("twilio/callback_digit.json")["form"]
        url = LIVE_ENV["BASE_URL"] + "/webhooks/voice"
        answer = client.post("/webhooks/voice", data=form,
                             headers={"X-Twilio-Signature": signature(LIVE_ENV["TWILIO_AUTH_TOKEN"], url, form)})
        assert answer.status_code == 200 and "<Response>" in answer.text
    assert isinstance(provider, base.VoiceProvider) and isinstance(result, base.CallResult)
    outcome = {"to": to, "answered": result.answered, "digits": result.digits} if result.answered else \
        {k: seen[-1][k] for k in ("to", "answered", "digits")}
    assert outcome == {"to": to, "answered": True, "digits": "1"}


# ---------------------------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------------------------
BALANCE_TOOL = {"name": "get_my_balance", "description": "יתרת הדירה של הפונה", "strict": True,
                "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}


def llm_provider(impl: str, *answers: str):
    if impl == "mock":
        return MockLLM()
    import anthropic
    import httpx2

    queue = list(answers)

    def handler(request):
        data = fixture(queue.pop(0) if len(queue) > 1 else queue[0])
        return httpx2.Response(data["status"], json=data["json"], headers={"request-id": "req_fixture"})

    client = anthropic.Anthropic(api_key=LIVE_ENV["ANTHROPIC_API_KEY"], max_retries=0,
                                 http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))
    return AnthropicLLM(client)


def test_llm_tool_call_then_answer_from_the_tool_result(impl, live_env):
    llm = llm_provider(impl, "anthropic/tool_use.json", "anthropic/text_after_tool.json")
    assert isinstance(llm, base.LLMProvider)
    history = [{"role": "user", "content": "מה היתרה שלי?"}]
    turn = llm.run_turn("אתה עוזר אוטומטי של ועד הבית.", history, [BALANCE_TOOL])
    assert isinstance(turn, base.LLMTurn) and turn.confident is True
    [call] = turn.tool_calls
    assert isinstance(call, base.ToolCall) and (call.name, call.arguments) == ("get_my_balance", {}) and call.id
    history += [{"role": "assistant", "content": [{"type": "tool_use", "id": call.id, "name": call.name, "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call.id, "content": "היתרה לתשלום: 350.00 ₪"}]}]
    final = llm.run_turn("אתה עוזר אוטומטי של ועד הבית.", history, [BALANCE_TOOL])
    assert final.tool_calls == [] and "350.00" in (final.text or "") and final.confident is True


def test_llm_says_when_it_did_not_understand(impl, live_env):
    llm = llm_provider(impl, "anthropic/text_unsure.json")
    turn = llm.run_turn("אתה עוזר אוטומטי של ועד הבית.", [{"role": "user", "content": "מה דעתך על מזג האוויר בפריז"}], [BALANCE_TOOL])
    assert turn.tool_calls == [] and turn.text and turn.confident is False
