"""What is specific to each real adapter (the shared behaviour is in contract_suite.py):
the exact requests they send, how they treat the providers' errors, and the safety rules
of package 8. Transport is always the fixture replay: no network."""
from __future__ import annotations

import base64
import json
import threading
import time
from urllib.parse import parse_qs

import pytest
from sqlalchemy import func, select

from app.adapters import base
from app.adapters._http import HttpResponse, ProviderError, multipart_body, nest_form
from app.adapters.grow_payments import GrowPayments, estimated_fee, split_payment_id
from app.adapters.morning_invoices import MorningInvoices
from app.adapters.twilio_voice import TwilioVoice, call_twiml
from app.adapters.whatsapp_cloud import (
    TemplateError,
    WhatsAppCloudMessaging,
    template_catalog,
    template_variables,
)
from app.core import files, messaging
from app.core import models as m

from .conftest import LIVE_ENV, ReplayTransport, fixture

PDF = b"%PDF-1.4 fixture\n%%EOF\n"


# =============================== WhatsApp ===============================
def wa(*routes) -> tuple[WhatsAppCloudMessaging, ReplayTransport]:
    transport = ReplayTransport(list(routes) or [("POST", "/messages", "whatsapp/send_ok.json")])
    return WhatsAppCloudMessaging(transport), transport


def test_whatsapp_text_request_shape(live_env):
    provider, transport = wa()
    message_id = provider.send_text("+972501234567", "שלום דנה")
    [call] = transport.calls
    assert message_id.startswith("wamid.")
    assert call.url == "https://graph.facebook.com/v23.0/106540352242922/messages"
    assert call.headers["Authorization"] == f"Bearer {LIVE_ENV['WHATSAPP_ACCESS_TOKEN']}"
    assert call.json() == {"messaging_product": "whatsapp", "recipient_type": "individual", "to": "972501234567",
                           "type": "text", "text": {"preview_url": False, "body": "שלום דנה"}}


def test_whatsapp_template_sends_only_the_variables_of_the_approved_wording(live_env):
    provider, transport = wa()
    params = {"recipient_name": "דנה לוי", "unit_number": "7", "period": "ינואר 2027", "amount": "350.00",
              "payment_link": "https://pay.example.test/l/1", "building_address": "הדקל 12", "bank_name": "הבינלאומי",
              "bank_branch": "045", "bank_account": "000123456",
              "text": "הנוסח המלא שה-mock מציג\nבשתי שורות", "internal_id": 99}
    provider.send_template("+972501234567", "payment_request", params)
    template = transport.calls[0].json()["template"]
    assert (template["name"], template["language"]) == ("payment_request", {"code": "he"})
    [body] = template["components"]
    sent = {p["parameter_name"]: p["text"] for p in body["parameters"]}
    assert set(sent) == set(template_variables("payment_request")), "exactly the template's variables: no `text`, no extras"
    assert sent["brand_name"] == "ועדי" and sent["amount"] == "350.00" and all(p["type"] == "text" for p in body["parameters"])


def test_whatsapp_template_with_a_missing_variable_is_not_sent(live_env):
    provider, transport = wa()
    with pytest.raises(TemplateError, match="bank_account"):
        provider.send_template("+972501234567", "payment_request", {"recipient_name": "דנה", "unit_number": "7",
                                                                    "period": "1", "amount": "1", "payment_link": "x",
                                                                    "building_address": "a", "bank_name": "b", "bank_branch": "c"})
    with pytest.raises(TemplateError):
        provider.send_template("+972501234567", "no_such_template", {})
    assert transport.calls == []


def test_whatsapp_template_parameter_has_no_newlines(live_env):
    provider, transport = wa()
    provider.send_template("+972501234567", "owner_alert", {"alert": "שורה א\nשורה ב\t\tסוף", "kind": "x"})
    [alert] = [p for p in transport.calls[0].json()["template"]["components"][0]["parameters"] if p["parameter_name"] == "alert"]
    assert "\n" not in alert["text"] and "\t" not in alert["text"] and "שורה א" in alert["text"] and "שורה ב" in alert["text"]


def test_every_template_the_core_enriches_gets_building_fields(db, building):
    """app.core.messaging adds the building's address and bank details, so templates that
    name them can be sent (the "params_missing_from_sender" list of package 4)."""
    b = building["building"]
    row = messaging.send_template(db, "+972501234567", "payment_request", {"recipient_name": "דנה", "text": "x"}, building_id=b.id,
                                  proactive=False)
    params = row.payload_json["params"]
    assert (params["building_address"], params["bank_name"], params["bank_branch"], params["bank_account"]) == \
        ("הדקל 12", "הבינלאומי", "045", "000123456")
    kept = messaging.send_template(db, "+972501234567", "payment_request", {"building_address": "אחר", "text": "x"},
                                   building_id=b.id, proactive=False)
    assert kept.payload_json["params"]["building_address"] == "אחר", "a value of the sender is never overwritten"
    assert json.loads(json.dumps(template_catalog()))["payment_request"]["variables"]


def test_whatsapp_text_outside_the_24_hour_window_falls_back_to_a_template(live_env):
    provider, transport = wa(("POST", "/messages", ["whatsapp/error_outside_window.json", "whatsapp/send_ok.json"]))
    assert provider.send_text("+972501234567", "הפנייה שלך טופלה.\nתודה").startswith("wamid.")
    first, second = (call.json() for call in transport.calls)
    assert first["type"] == "text" and second["type"] == "template" and second["template"]["name"] == "service_message"
    sent = {p["parameter_name"]: p["text"] for p in second["template"]["components"][0]["parameters"]}
    assert "הפנייה שלך טופלה" in sent["message_text"] and "\n" not in sent["message_text"]


def test_whatsapp_other_errors_are_raised_with_metas_code_and_without_the_token(live_env):
    provider, _ = wa(("POST", "/messages", "whatsapp/error_invalid_token.json"))
    with pytest.raises(ProviderError) as info:
        provider.send_text("+972501234567", "שלום")
    assert info.value.code == "190" and info.value.status == 401
    assert LIVE_ENV["WHATSAPP_ACCESS_TOKEN"] not in str(info.value)


def test_whatsapp_login_code_goes_out_as_the_authentication_template(live_env):
    provider, transport = wa()
    provider.send_text("+972501234567", "קוד הכניסה שלך לועדי: 482913\nהקוד תקף ל-10 דקות. אם לא ביקשת קוד, אפשר להתעלם מההודעה.")
    template = transport.calls[0].json()["template"]
    assert template["name"] == "login_code"
    body, button = template["components"]
    assert body == {"type": "body", "parameters": [{"type": "text", "text": "482913"}]}
    assert (button["type"], button["sub_type"], button["parameters"]) == ("button", "url", [{"type": "text", "text": "482913"}])


def test_whatsapp_document_is_uploaded_then_sent_and_falls_back_to_the_document_template(live_env):
    key = files.get_storage().save("contract/kabala-17.pdf", PDF)
    provider, transport = wa(("POST", "/media", "whatsapp/media_upload_ok.json"),
                             ("POST", "/messages", ["whatsapp/error_outside_window.json", "whatsapp/send_ok.json"]))
    provider.send_document("+972501234567", key, "קבלה מספר 17")
    upload, free, template = transport.calls
    assert upload.url.endswith("/106540352242922/media") and b"%PDF-1.4" in upload.body and b'filename="kabala-17.pdf"' in upload.body
    assert free.json()["document"] == {"id": "1166846181421424", "caption": "קבלה מספר 17", "filename": "kabala-17.pdf"}
    header, body = template.json()["template"]["components"]
    assert template.json()["template"]["name"] == "document_delivery"
    assert header == {"type": "header", "parameters": [{"type": "document", "document": {"id": "1166846181421424", "filename": "kabala-17.pdf"}}]}
    assert {p["parameter_name"]: p["text"] for p in body["parameters"]}["document_title"] == "קבלה מספר 17"


def test_whatsapp_inbound_image_is_downloaded_into_storage_and_button_payload_becomes_text(live_env):
    provider, transport = wa(("GET", "/MEDIA_ID_1", "whatsapp/media_lookup_ok.json"),
                             ("GET", "lookaside.fbsbx.com", HttpResponse(200, {"content-type": "image/jpeg"}, b"\xff\xd8jpeg-bytes")))
    [image] = provider.parse_webhook(fixture("whatsapp/webhook_image.json")["payload"])
    assert image.text == "הנה תמונה" and image.media_path.endswith(".jpg") and image.media_path.startswith("inbound/")
    assert files.get_storage().read(image.media_path) == b"\xff\xd8jpeg-bytes"
    assert all(call.headers["Authorization"].startswith("Bearer ") for call in transport.calls)
    [button] = provider.parse_webhook(fixture("whatsapp/webhook_button.json")["payload"])
    assert button.text == "approve:quote:7", "the committee's button reaches committee_commands as its payload"
    assert provider.parse_statuses(fixture("whatsapp/webhook_statuses.json")["payload"]) == [
        ("wamid.HBgMOTcyNTAxMjM0NTY3FQIAERgSFIXTURE0001", "delivered")]


def test_whatsapp_media_that_cannot_be_fetched_does_not_lose_the_message(live_env):
    provider, _ = wa(("GET", "/MEDIA_ID_1", "whatsapp/error_invalid_token.json"))
    [image] = provider.parse_webhook(fixture("whatsapp/webhook_image.json")["payload"])
    assert image.text == "הנה תמונה" and image.media_path is None


def test_whatsapp_unconfigured_adapter_explains(monkeypatch):
    from app.core.config import reset_settings_cache

    reset_settings_cache()
    with pytest.raises(ProviderError, match="WHATSAPP_ACCESS_TOKEN"):
        WhatsAppCloudMessaging(ReplayTransport([])).send_text("+972501234567", "x")


def test_every_template_in_the_file_is_well_formed():
    data = json.loads((files.Path(__file__).resolve().parents[2] / "app/agent/templates/whatsapp_templates.json").read_text("utf-8"))
    names = [t["name"] for t in data["templates"]]
    assert len(names) == len(set(names)) and {"service_message", "document_delivery"} <= set(names)
    assert [t["name"] for t in data["authentication_templates"]] == ["login_code"] and "login_code" in template_catalog()
    for template in data["templates"]:
        if template["name"] == "payment_receipt":       # never sent as a template: the receipt goes out as a document
            continue
        assert not template.get("params_missing_from_sender"), f"{template['name']}: the sender still does not pass every variable"
        for name in template_variables(template["name"]):
            assert name.replace("_", "").isalnum()


# =============================== Grow ===============================
def grow(*routes) -> tuple[GrowPayments, ReplayTransport]:
    transport = ReplayTransport(list(routes))
    return GrowPayments(transport), transport


def field_of(call, name: str) -> str:
    return call.text.split(f'name="{name}"\r\n\r\n')[1].split("\r\n")[0]


def test_grow_payment_process_request(live_env, building):
    provider, transport = grow(("POST", "createPaymentProcess", "grow/create_payment_process_ok.json"))
    b, unit = building["building"], building["unit"]
    link = provider.create_payment_link(b.id, unit.id, 35_050, "תשלום לבית המשותף הדקל 12, דירה 7 (ינואר)", True)
    [call] = transport.calls
    assert call.url == "https://sandbox.meshulam.co.il/api/light/server/1.0/createPaymentProcess"
    assert call.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert (field_of(call, "userId"), field_of(call, "pageCode"), field_of(call, "sum")) == ("user-fixture-1", "page-fixture-1", "350.50")
    assert (field_of(call, "pageField[fullName]"), field_of(call, "pageField[phone]")) == ("דנה לוי", "0501234567")
    assert field_of(call, "cField1") == f"b{b.id}u{unit.id}" and len(field_of(call, "cField3")) == 32
    assert "," not in field_of(call, "description") and "(" not in field_of(call, "description"), "no special characters"
    assert field_of(call, "successUrl") == "https://app.example.test/pay/thanks"
    assert "saveCardToken" not in call.text, "no card token is saved unless GROW_OFFER_STANDING_CHARGE is switched on"
    assert (link.id, link.url) == ("332002", "https://sandbox.meshulam.co.il/purchase?b=FIXTURE")


def test_grow_card_token_only_when_switched_on(live_env, building, monkeypatch):
    from app.core.config import reset_settings_cache

    monkeypatch.setenv("GROW_OFFER_STANDING_CHARGE", "true")
    reset_settings_cache()
    provider, transport = grow(("POST", "createPaymentProcess", "grow/create_payment_process_ok.json"))
    provider.create_payment_link(building["building"].id, building["unit"].id, 35_000, "תשלום", True)
    assert field_of(transport.calls[0], "saveCardToken") == "1"
    provider.create_payment_link(building["building"].id, building["unit"].id, 35_000, "תשלום", False)
    assert "saveCardToken" not in transport.calls[1].text


def test_grow_building_without_its_own_clearing_account_gets_no_link(live_env, building, db):
    """Plan principle 1: residents' money is never cleared through a company account."""
    building["building"].payment_provider_account_ref = None
    db.commit()
    provider, transport = grow()
    with pytest.raises(ProviderError, match="clearing account of its own"):
        provider.create_payment_link(building["building"].id, building["unit"].id, 35_000, "תשלום", False)
    assert transport.calls == []


def test_grow_refused_process_raises_with_grows_code(live_env, building):
    provider, _ = grow(("POST", "createPaymentProcess", "grow/create_payment_process_error.json"))
    with pytest.raises(ProviderError) as info:
        provider.create_payment_link(building["building"].id, building["unit"].id, 35_000, "תשלום", False)
    assert info.value.code == "302"


def test_grow_token_charge_request_refund_and_ledger(live_env, building, db):
    provider, transport = grow(("POST", "createTransactionWithToken", "grow/token_charge_ok.json"),
                               ("POST", "refundTransaction", "grow/refund_ok.json"))
    b = building["building"]
    result = provider.charge_token(b.id, "tok-fixture-1", 35_000, "mandate-1-2027-01-1")
    call = transport.calls[0]
    assert (field_of(call, "cardToken"), field_of(call, "sum"), field_of(call, "paymentType")) == ("tok-fixture-1", "350.00", "2")
    assert field_of(call, "transactionUniqueIdentifier").isdigit() and field_of(call, "pageField[fullName]") == "דנה לוי"
    assert result.success and split_payment_id(result.provider_payment_id) == ("145222220", "d79e09e5d4g20c41ihz8473f0h6h6h6973")
    assert result.fee_agorot == estimated_fee(35_000, "card") == 610 and estimated_fee(35_000, "bit") == 715
    db.rollback()
    ledger = db.scalar(select(m.Job).where(m.Job.name == "grow_charge"))
    assert ledger.run_key == "grow_charge:mandate-1-2027-01-1" and json.loads(ledger.error)["success"] is True

    assert provider.refund("mockpay_abc", 100).error_code == "unknown_payment"
    assert provider.refund(result.provider_payment_id, 100).error_code == "unknown_payment", "no payment row: no building to refund from"
    db.add(m.Payment(building_id=b.id, unit_id=building["unit"].id, amount_agorot=35_000, fee_agorot=610, method="card",
                     provider_payment_id=result.provider_payment_id, source="webhook"))
    db.commit()
    refund = provider.refund(result.provider_payment_id, 35_000)
    call = transport.to("refundTransaction")[0]
    assert refund.success and refund.provider_refund_id == "145333330"
    assert (field_of(call, "transactionId"), field_of(call, "refundSum"), field_of(call, "userId")) == ("145222220", "350.00", "user-fixture-1")


def test_form_helpers_round_trip():
    body, headers = multipart_body({"a": "1", "skip": None, "pageField[fullName]": "דנה לוי"})
    assert b'name="skip"' not in body and "דנה לוי".encode() in body and "boundary=" in headers["Content-Type"]
    assert nest_form({"status": "1", "data[sum]": "350", "data[customFields][cField1]": "b1u2"}) == \
        {"status": "1", "data": {"sum": "350", "customFields": {"cField1": "b1u2"}}}


# =============================== Morning ===============================
def morning(*extra) -> tuple[MorningInvoices, ReplayTransport]:
    transport = ReplayTransport([*extra, ("POST", "/account/token", "morning/token_ok.json"),
                                 ("POST", "/documents", "morning/document_ok.json"),
                                 ("GET", "files.greeninvoice.co.il", HttpResponse(200, {}, PDF))])
    return MorningInvoices(transport), transport


CUSTOMER = base.InvoiceCustomer(name="נציגות הבית המשותף הדקל 12", address="הדקל 12, חולון", email="vaad@example.test")
LINES = [base.InvoiceLine("דמי ניהול לחודש 2027-01, 24 דירות", 1, 93_600)]


def test_morning_document_request(live_env, db):
    provider, transport = morning()
    doc = provider.issue_tax_invoice(CUSTOMER, LINES)
    token_call, document_call, pdf_call = transport.calls
    assert token_call.url == "https://api.greeninvoice.co.il/api/v1/account/token"
    assert token_call.json() == {"id": LIVE_ENV["MORNING_API_ID"], "secret": LIVE_ENV["MORNING_API_SECRET"]}
    assert document_call.headers["Authorization"] == "Bearer fixture.jwt.value"
    body = document_call.json()
    assert (body["type"], body["currency"], body["lang"]) == (305, "ILS", "he")
    assert body["client"] == {"name": CUSTOMER.name, "add": False, "address": CUSTOMER.address, "emails": [CUSTOMER.email]}
    assert body["income"] == [{"description": LINES[0].description, "quantity": 1, "price": 936.0, "currency": "ILS", "vatType": 1}]
    assert (doc.number, doc.provider_doc_id, doc.pdf_path) == (10021, "5f3c2b1a-0000-4000-8000-fixture00001", "company_invoices/morning-10021.pdf")
    assert pdf_call.method == "GET" and files.get_storage().read(doc.pdf_path) == PDF


def test_morning_same_lines_twice_issue_one_invoice(live_env, db):
    """Open issue 10 of package 3: the caller's transaction fails after Morning answered and the
    job runs again. The second call must return the first document, not issue a second."""
    provider, transport = morning()
    first = provider.issue_tax_invoice(CUSTOMER, LINES)
    second = MorningInvoices(transport).issue_tax_invoice(CUSTOMER, LINES)          # a new process, same ledger
    assert second == first and len(transport.to("/documents")) == 1
    other = provider.issue_tax_invoice(CUSTOMER, [base.InvoiceLine("דמי ניהול לחודש 2027-02, 24 דירות", 1, 93_600)])
    assert len(transport.to("/documents")) == 2 and other.number == 10021
    assert len(transport.to("/account/token")) == 1, "the access token is reused until it expires"
    db.rollback()
    assert db.scalar(select(func.count()).select_from(m.Job).where(m.Job.name == "morning_invoice")) == 2


def test_morning_errors(live_env, db):
    provider, _ = morning(("POST", "/documents", "morning/document_error.json"))
    with pytest.raises(ProviderError) as info:
        provider.issue_tax_invoice(CUSTOMER, LINES)
    assert info.value.code == "1012"
    assert db.scalar(select(func.count()).select_from(m.Job).where(m.Job.name == "morning_invoice")) == 0, "nothing issued, nothing stored"
    bad_key, _ = morning(("POST", "/account/token", "morning/token_bad_key.json"))
    with pytest.raises(ProviderError, match="API key"):
        bad_key.issue_tax_invoice(CUSTOMER, LINES)


def test_morning_invoice_stands_when_the_pdf_cannot_be_downloaded(live_env, db):
    provider, transport = morning(("GET", "files.greeninvoice.co.il", HttpResponse(500, {}, b"")))
    doc = provider.issue_tax_invoice(CUSTOMER, LINES)
    assert doc.number == 10021 and doc.pdf_path == ""
    assert MorningInvoices(transport).issue_tax_invoice(CUSTOMER, LINES).number == 10021 and len(transport.to("/documents")) == 1


# =============================== Twilio ===============================
def test_twilio_call_request(live_env):
    transport = ReplayTransport([("POST", "/Calls.json", "twilio/create_call_ok.json")])
    provider = TwilioVoice(transport, background=False)
    result = provider.call_and_collect("+972521111111", "emergency_he", 30)
    [call] = transport.calls
    assert result == base.CallResult(answered=False, digits=None), "the answer arrives later, at /webhooks/voice"
    assert call.url == "https://api.twilio.com/2010-04-01/Accounts/ACtest/Calls.json"
    assert base64.b64decode(call.headers["Authorization"].split()[1]).decode() == f"ACtest:{LIVE_ENV['TWILIO_AUTH_TOKEN']}"
    form = {k: v[0] for k, v in parse_qs(call.text).items()}
    assert (form["To"], form["From"], form["Timeout"]) == ("+972521111111", "+97233741234", "30")
    assert form["StatusCallback"] == "https://app.example.test/webhooks/voice" and form["StatusCallbackEvent"] == "completed"
    assert form["Twiml"] == call_twiml("emergency_he")
    assert '<Gather input="dtmf" numDigits="1"' in form["Twiml"] and 'action="https://app.example.test/webhooks/voice"' in form["Twiml"]
    assert "https://app.example.test/media/audio/emergency_he.mp3" in form["Twiml"]
    assert provider.started == [{"to": "+972521111111", "audio_key": "emergency_he", "timeout_sec": 30,
                                 "sid": "CAfixture0000000000000000000000001", "error": None}]


def test_twilio_call_does_not_block_the_caller(live_env):
    """Open issue 2 of package 5: the emergency path must not wait for the telephone."""
    released, done = threading.Event(), threading.Event()

    class SlowTransport:
        def request(self, method, url, **kwargs):
            released.wait(timeout=10)                   # Twilio "takes a long time"
            done.set()
            data = fixture("twilio/create_call_ok.json")
            return HttpResponse(data["status"], {}, json.dumps(data["json"]).encode())

    provider = TwilioVoice(SlowTransport())             # background=True: the production setting
    started = time.monotonic()
    result = provider.call_and_collect("+972521111111", "emergency_he", 30)
    elapsed = time.monotonic() - started
    assert result == base.CallResult(False, None) and elapsed < 0.5 and not done.is_set()
    released.set()
    assert done.wait(timeout=10)
    for _ in range(100):
        if provider.started[0]["sid"]:
            break
        time.sleep(0.01)
    assert provider.started[0]["sid"] == "CAfixture0000000000000000000000001"


def test_twilio_failure_to_start_a_call_never_raises_into_the_emergency_path(live_env):
    provider = TwilioVoice(ReplayTransport([("POST", "/Calls.json", "twilio/create_call_error.json")]), background=False)
    assert provider.call_and_collect("+97200", "emergency_he", 30) == base.CallResult(False, None)
    assert "21211" not in (provider.started[0]["error"] or "") and "not a valid phone number" in provider.started[0]["error"]
    with pytest.raises(ValueError):
        provider.call_and_collect("+972521111111", "../../etc/passwd", 30)


def test_twilio_unconfigured_adapter_explains():
    with pytest.raises(ProviderError, match="TWILIO_ACCOUNT_SID"):
        TwilioVoice(ReplayTransport([]), background=False).call_and_collect("+972521111111", "emergency_he", 30)


def test_emergency_audio_is_served_publicly_for_the_telephony_provider(client):
    answer = client.get("/media/audio/emergency_he.mp3")
    assert answer.status_code == 200 and answer.headers["content-type"] == "audio/mpeg" and len(answer.content) > 100
    for bad in ("/media/audio/nothing.mp3", "/media/audio/emergency_he.txt", "/media/audio/..%2Femergency_he.mp3"):
        assert client.get(bad).status_code == 404
