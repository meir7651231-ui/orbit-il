"""Provider factory. PROVIDER_MODE=mock (default) loads the mocks; `live` loads the
real adapters, which packages 4 and 8 add under the module names listed below.

Usage:  from app.adapters import factory;  factory.get_messaging().send_text(...)
(For messages to people prefer app.core.messaging, which applies the sending window.)
Tests may inject a fake with factory.override("messaging", obj) and clear with reset().
"""
from __future__ import annotations

import importlib
from typing import Any

from app.adapters.base import (
    InboundEmailProvider,
    InvoiceProvider,
    LLMProvider,
    MessagingProvider,
    PaymentProvider,
    VoiceProvider,
    WeatherWarningProvider,
)
from app.core.config import get_settings

# kind -> (mock module, mock class, live module, live class)
_REGISTRY: dict[str, tuple[str, str, str, str]] = {
    "messaging": ("app.adapters.mock_messaging", "MockMessaging", "app.adapters.whatsapp_cloud", "WhatsAppCloudMessaging"),
    "payments": ("app.adapters.mock_payments", "MockPayments", "app.adapters.grow_payments", "GrowPayments"),
    "invoices": ("app.adapters.mock_invoices", "MockInvoices", "app.adapters.morning_invoices", "MorningInvoices"),
    "voice": ("app.adapters.mock_voice", "MockVoice", "app.adapters.twilio_voice", "TwilioVoice"),
    "llm": ("app.adapters.mock_llm", "MockLLM", "app.adapters.anthropic_llm", "AnthropicLLM"),
    # ADDITIONS (package 10): bills by e-mail, official weather warnings
    "inbound_email": ("app.adapters.mock_inbound_email", "MockInboundEmail", "app.adapters.mailgun_inbound", "MailgunInboundEmail"),
    "weather": ("app.adapters.mock_weather", "MockWeather", "app.adapters.ims_weather", "ImsWeather"),
}

_instances: dict[str, Any] = {}
_overrides: dict[str, Any] = {}


class ProviderNotAvailable(RuntimeError):
    pass


def _get(kind: str) -> Any:
    if kind in _overrides:
        return _overrides[kind]
    if kind not in _instances:
        mock_module, mock_class, live_module, live_class = _REGISTRY[kind]
        if get_settings().is_mock:
            module_name, class_name = mock_module, mock_class
        else:
            module_name, class_name = live_module, live_class
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            raise ProviderNotAvailable(
                f"PROVIDER_MODE=live but {exc.name or module_name} cannot be imported "
                f"(the real adapters need the `prod` extra: pip install '.[prod]'). Use PROVIDER_MODE=mock."
            ) from exc
        _instances[kind] = getattr(module, class_name)()
    return _instances[kind]


def get_messaging() -> MessagingProvider:
    return _get("messaging")


def get_payments() -> PaymentProvider:
    return _get("payments")


def get_invoices() -> InvoiceProvider:
    return _get("invoices")


def get_voice() -> VoiceProvider:
    return _get("voice")


def get_llm() -> LLMProvider:
    return _get("llm")


def get_inbound_email() -> InboundEmailProvider:
    return _get("inbound_email")


def get_weather() -> WeatherWarningProvider:
    return _get("weather")


def override(kind: str, instance: Any) -> None:
    if kind not in _REGISTRY:
        raise KeyError(kind)
    _overrides[kind] = instance


def reset() -> None:
    """Forget cached instances and overrides (tests, settings changes)."""
    _instances.clear()
    _overrides.clear()
