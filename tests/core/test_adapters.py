"""Provider interfaces (binding contract of plan 5.2) and the mock implementations."""
from __future__ import annotations

import inspect
import re

import pytest
from pypdf import PdfReader

from app.adapters import base, factory
from app.adapters.base import InvoiceCustomer, InvoiceLine
from app.adapters.mock_invoices import MockInvoices
from app.adapters.mock_llm import FALLBACK_TEXT, MockLLM, Rule
from app.adapters.mock_messaging import MockMessaging
from app.adapters.mock_payments import MockPayments
from app.adapters.mock_voice import MockVoice
from app.core import files
from app.core.config import reset_settings_cache
from tests.conftest import REPO

PROTOCOLS = {"MessagingProvider": MockMessaging, "PaymentProvider": MockPayments, "InvoiceProvider": MockInvoices,
             "VoiceProvider": MockVoice, "LLMProvider": MockLLM}


def plan_interfaces() -> dict[str, dict[str, str]]:
    """{protocol: {method: normalised signature}} parsed from the code block of plan 5.2."""
    text = (REPO / "00-master-plan.md").read_text(encoding="utf-8")
    block = text[text.index("class MessagingProvider(Protocol):"):text.index("**מימושי mock:**")]
    block = re.sub(r"#.*", "", block)
    result: dict[str, dict[str, str]] = {}
    for class_match in re.finditer(r"class (\w+)\(Protocol\):(.*?)(?=\nclass |\n```|\Z)", block, re.S):
        methods = {}
        for method in re.finditer(r"def (\w+)\((.*?)\)\s*->\s*([^:]+):", class_match.group(2), re.S):
            signature = f"({method.group(2)}) -> {method.group(3)}"
            methods[method.group(1)] = re.sub(r"\s+", "", signature)
        result[class_match.group(1)] = methods
    return result


def test_plan_defines_five_interfaces_with_ten_methods():
    interfaces = plan_interfaces()
    assert set(interfaces) == set(PROTOCOLS)
    assert sum(len(methods) for methods in interfaces.values()) == 11


@pytest.mark.parametrize("name", sorted(PROTOCOLS))
def test_interface_signatures_are_exactly_those_of_the_plan(name):
    protocol = getattr(base, name)
    expected = plan_interfaces()[name]
    actual = {method: re.sub(r"\s+", "", str(inspect.signature(fn)).replace("'", ""))
              for method, fn in vars(protocol).items() if inspect.isfunction(fn) and not method.startswith("_")}
    assert actual == expected


@pytest.mark.parametrize("name", sorted(PROTOCOLS))
def test_mock_implements_interface_with_same_signatures(name):
    protocol, mock_class = getattr(base, name), PROTOCOLS[name]
    assert isinstance(mock_class(), protocol)
    for method in plan_interfaces()[name]:
        wanted = list(inspect.signature(getattr(protocol, method)).parameters)
        assert list(inspect.signature(getattr(mock_class, method)).parameters) == wanted, method


def test_factory_returns_mocks_by_default_and_explains_live_mode(monkeypatch):
    assert isinstance(factory.get_messaging(), MockMessaging)
    assert isinstance(factory.get_payments(), MockPayments)
    assert isinstance(factory.get_invoices(), MockInvoices)
    assert isinstance(factory.get_voice(), MockVoice)
    assert isinstance(factory.get_llm(), MockLLM)
    assert factory.get_llm() is factory.get_llm()
    monkeypatch.setenv("PROVIDER_MODE", "live")
    reset_settings_cache()
    factory.reset()
    # EDITED by package 8 (docs/changes.md): the real adapters exist now, so live mode loads them; the
    # explanation for a missing adapter module is checked on a registry entry that points nowhere.
    assert type(factory.get_payments()).__name__ == "GrowPayments"
    monkeypatch.setitem(factory._REGISTRY, "payments",
                        ("app.adapters.mock_payments", "MockPayments", "app.adapters.not_written_yet", "Nothing"))
    factory.reset()
    with pytest.raises(factory.ProviderNotAvailable, match="PROVIDER_MODE=mock"):
        factory.get_payments()


# ---- payments -------------------------------------------------------------------
def test_mock_payments_token_charge_decline_idempotency_refund():
    payments = MockPayments()
    ok = payments.charge_token(1, "mocktok_abc", 35_000, "charge:1:2027-01")
    assert ok.success and ok.provider_payment_id and ok.fee_agorot == round(35_000 * 0.014) + 120
    again = payments.charge_token(1, "mocktok_abc", 35_000, "charge:1:2027-01")
    assert again.provider_payment_id == ok.provider_payment_id, "same idempotency key, same result"
    declined = payments.charge_token(1, "mocktok_abc", 35_013, "charge:2:2027-01")
    assert (declined.success, declined.error_code, declined.provider_payment_id) == (False, "declined", None)
    assert not payments.charge_token(1, "unknown-token", 35_000, "charge:3:2027-01").success
    refund = payments.refund(ok.provider_payment_id, 10_000)
    assert refund.success and refund.provider_refund_id
    assert not payments.refund(ok.provider_payment_id, 0).success


def test_mock_payments_link_and_webhook_parsing():
    payments = MockPayments()
    link = payments.create_payment_link(3, 17, 35_000, "דמי ועד", allow_recurring=True)
    payload = payments.build_webhook_payload(link.id, method="card", recurring=True)
    event = payments.parse_webhook(payload)
    assert (event.unit_ref, event.amount_agorot, event.status, event.method) == ("3:17", 35_000, "succeeded", "card")
    assert event.token.startswith("mocktok_") and base.parse_unit_ref(event.unit_ref) == (3, 17)
    assert MockPayments().get_link(link.id)["status"] == "paid", "link state survives a restart"
    with pytest.raises(ValueError):
        payments.create_payment_link(3, 17, 0, "x", False)


# ---- voice ----------------------------------------------------------------------
def test_mock_voice_follows_script_per_number():
    voice = MockVoice()
    voice.set_script({"+972501110001": [{"answered": False}, {"answered": True, "digits": "1"}],
                      "+972501110002": {"answered": True, "digits": "2"}})
    first = voice.call_and_collect("+972501110001", "emergency_he", 30)
    second = voice.call_and_collect("+972501110001", "emergency_he", 30)
    third = voice.call_and_collect("+972501110001", "emergency_he", 30)
    assert (first.answered, first.digits) == (False, None)
    assert (second.answered, second.digits) == (True, "1") == (third.answered, third.digits)
    assert voice.call_and_collect("+972501110002", "emergency_he", 30).digits == "2"
    unknown = voice.call_and_collect("+972509999999", "emergency_he", 30)
    assert (unknown.answered, unknown.digits) == (True, "1")
    voice.set_script({}, default={"answered": False})
    assert voice.call_and_collect("+972509999999", "emergency_he", 30).answered is False
    assert len(voice.calls) == 6


# ---- invoices -------------------------------------------------------------------
def test_mock_invoices_issue_numbered_pdfs():
    invoices = MockInvoices()
    customer = InvoiceCustomer(name="נציגות הבית המשותף הדקל 12", address="הדקל 12, רעננה")
    first = invoices.issue_tax_invoice(customer, [InvoiceLine("דמי ניהול ינואר 2027", 24, 3_900)])
    second = MockInvoices().issue_tax_invoice(customer, [InvoiceLine("דמי ניהול פברואר 2027", 24, 3_900)])
    assert second.number == first.number + 1
    assert first.total_agorot == 93_600 and first.vat_agorot == round(93_600 * 18 / 118)
    pdf_path = files.get_storage().local_path(first.pdf_path)
    assert pdf_path.read_bytes().startswith(b"%PDF")
    text = PdfReader(str(pdf_path)).pages[0].extract_text()
    assert str(first.number) in text and "936.00" in text
    with pytest.raises(ValueError):
        invoices.issue_tax_invoice(customer, [])


# ---- LLM ------------------------------------------------------------------------
TOOLS = [{"name": name} for name in ("get_my_balance", "get_payment_link", "open_ticket", "request_human", "report_emergency")]


def user(text):
    return [{"role": "user", "content": text}]


def test_mock_llm_is_deterministic_and_rule_based():
    llm = MockLLM()
    turn = llm.run_turn("system", user("מה היתרה שלי?"), TOOLS)
    assert turn.text is None and [c.name for c in turn.tool_calls] == ["get_my_balance"] and turn.confident
    assert llm.run_turn("system", user("מה היתרה שלי?"), TOOLS).tool_calls[0].name == "get_my_balance"
    assert llm.run_turn("s", user("יש ריח של גז בחדר המדרגות"), TOOLS).tool_calls[0].name == "report_emergency"
    assert llm.run_turn("s", user("אני רוצה לדבר עם נציג"), TOOLS).tool_calls[0].name == "request_human"
    ticket = llm.run_turn("s", user("יש נזילה בלובי"), TOOLS).tool_calls[0]
    assert ticket.name == "open_ticket" and ticket.arguments == {"description": "יש נזילה בלובי"}
    unknown = llm.run_turn("s", user("מה דעתך על מזג האוויר בפריז"), TOOLS)
    assert unknown.text == FALLBACK_TEXT and unknown.tool_calls == [] and unknown.confident is False


def test_mock_llm_only_calls_offered_tools_and_reads_tool_results():
    llm = MockLLM()
    assert llm.run_turn("s", user("מה היתרה שלי?"), []).tool_calls == [], "no tool call when the tool is not offered"
    history = user("מה היתרה שלי?") + [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "get_my_balance", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "היתרה לתשלום: 350 ₪"}]},
    ]
    turn = llm.run_turn("s", history, TOOLS)
    assert turn.text == "היתרה לתשלום: 350 ₪" and turn.tool_calls == []
    llm.add_rule(Rule(("חניה",), text="החניה באחריות הנציגות."))
    assert llm.run_turn("s", user("שאלה על חניה"), TOOLS).text == "החניה באחריות הנציגות."
    llm.fail = True
    with pytest.raises(RuntimeError):
        llm.run_turn("s", user("שלום"), TOOLS)
    assert len(llm.calls) == 4
