"""Writes tests/adapters/fixtures/*: the "recorded" answers the real adapters are tested against.

NOTHING here was recorded from a live account (the project has none yet). Every file was
written by hand from the provider's public documentation and says so in `_source`, including
what could not be confirmed. Identifiers are invented and deliberately do not look like real
credentials. Re-run after editing:   python tests/adapters/make_fixtures.py
"""
from __future__ import annotations

import json
from pathlib import Path

F = Path(__file__).resolve().parent / "fixtures"


def w(name: str, obj: dict) -> None:
    path = F / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# ---- WhatsApp Cloud API (Meta) --------------------------------------------------------------
SRC_WA = ("Written from Meta's public WhatsApp Cloud API documentation "
          "(developers.facebook.com/documentation/business-messaging/whatsapp), December 2026. "
          "Not recorded from a live account; ids are invented.")
OUT_ID = "wamid.HBgMOTcyNTAxMjM0NTY3FQIAERgSFIXTURE0001"


def wa_event(messages: list | None = None, statuses: list | None = None) -> dict:
    value: dict = {"messaging_product": "whatsapp",
                   "metadata": {"display_phone_number": "97233741234", "phone_number_id": "106540352242922"}}
    if messages is not None:
        value["contacts"] = [{"profile": {"name": "דנה לוי"}, "wa_id": "972501234567"}]
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "102290129340398", "changes": [{"value": value, "field": "messages"}]}]}


def whatsapp() -> None:
    w("whatsapp/send_ok.json", {"_source": SRC_WA, "status": 200, "json": {
        "messaging_product": "whatsapp", "contacts": [{"input": "972501234567", "wa_id": "972501234567"}],
        "messages": [{"id": OUT_ID}]}})
    w("whatsapp/media_upload_ok.json", {"_source": SRC_WA, "status": 200, "json": {"id": "1166846181421424"}})
    w("whatsapp/error_outside_window.json", {"_source": SRC_WA, "status": 400, "json": {"error": {
        "message": "(#131047) Re-engagement message", "type": "OAuthException", "code": 131047,
        "error_data": {"messaging_product": "whatsapp",
                       "details": "Message failed to send because more than 24 hours have passed since the customer "
                                  "last replied to this number."}, "fbtrace_id": "FIXTURE"}}})
    w("whatsapp/error_invalid_token.json", {"_source": SRC_WA, "status": 401, "json": {"error": {
        "message": "Invalid OAuth access token.", "type": "OAuthException", "code": 190, "fbtrace_id": "FIXTURE"}}})
    w("whatsapp/media_lookup_ok.json", {"_source": SRC_WA, "status": 200, "json": {
        "messaging_product": "whatsapp", "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=FIXTURE",
        "mime_type": "image/jpeg", "sha256": "fixture", "file_size": 12, "id": "MEDIA_ID_1"}})
    w("whatsapp/webhook_text.json", {"_source": SRC_WA, "payload": wa_event([
        {"from": "972501234567", "id": "wamid.FIXTURE_TEXT_1", "timestamp": "1798797600", "type": "text",
         "text": {"body": "יש נזילה בלובי"}}])})
    w("whatsapp/webhook_image.json", {"_source": SRC_WA, "payload": wa_event([
        {"from": "972501234567", "id": "wamid.FIXTURE_IMG_1", "timestamp": "1798797660", "type": "image",
         "image": {"caption": "הנה תמונה", "mime_type": "image/jpeg", "sha256": "fixture", "id": "MEDIA_ID_1"}}])})
    w("whatsapp/webhook_button.json", {"_source": SRC_WA, "payload": wa_event([
        {"from": "972501234567", "id": "wamid.FIXTURE_BTN_1", "timestamp": "1798797700", "type": "button",
         "button": {"payload": "approve:quote:7", "text": "אשר"},
         "context": {"from": "97233741234", "id": "wamid.FIXTURE_OUT"}}])})
    w("whatsapp/webhook_statuses.json", {"_source": SRC_WA, "payload": wa_event(None, [
        {"id": OUT_ID, "status": "delivered", "timestamp": "1798797800", "recipient_id": "972501234567"}])})


# ---- Grow (Meshulam) ------------------------------------------------------------------------
SRC_GROW = ("Written from Grow's public API reference (developers.grow.business), December 2026: createPaymentProcess, "
            "the server-to-server callback (field list quoted from the reference), approveTransaction, "
            "createTransactionWithToken, refundTransaction, getTransactionInfo. The reference publishes NO example of the "
            "JSON answers; the shape {status, err, data} used here is the one Grow/Meshulam integrations commonly show "
            "and is UNVERIFIED. Ids are invented.")
TX_ID, TX_TOKEN = "145111110", "c68d98d4c3f19b30hgy7362e9g5g5g5862"


def grow() -> None:
    w("grow/create_payment_process_ok.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 1, "err": "", "data": {"processId": 332002, "processToken": "f01644c3f19b30h825eg5g5g5g3b0",
                                         "url": "https://sandbox.meshulam.co.il/purchase?b=FIXTURE"}}})
    w("grow/create_payment_process_error.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 0, "err": {"id": 302, "message": "pageCode is not valid"}, "data": ""}})
    w("grow/callback_paid.json", {"_source": SRC_GROW, "form": {
        "err": "", "status": "1", "data[asmachta]": "0289199", "data[cardSuffix]": "1177", "data[cardType]": "Local",
        "data[cardTypeCode]": "1", "data[cardBrand]": "Mastercard", "data[cardBrandCode]": "2", "data[cardExp]": "0128",
        "data[firstPaymentSum]": "0", "data[periodicalPaymentSum]": "0", "data[status]": "שולם", "data[statusCode]": "2",
        "data[transactionTypeId]": "1", "data[paymentType]": "2", "data[sum]": "350", "data[paymentsNum]": "0",
        "data[allPaymentsNum]": "1", "data[paymentDate]": "05/01/27", "data[description]": "תשלום לבית המשותף",
        "data[fullName]": "דנה לוי", "data[payerPhone]": "0501234567", "data[payerEmail]": "",
        "data[transactionId]": TX_ID, "data[transactionToken]": TX_TOKEN, "data[processId]": "332002",
        "data[processToken]": "f01644c3f19b30h825eg5g5g5g3b0", "data[payerBankAccountDetails]": ""}})
    w("grow/get_transaction_info_ok.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 1, "err": "", "data": {"transactionId": TX_ID, "transactionToken": TX_TOKEN, "statusCode": "2", "sum": "350"}}})
    w("grow/get_transaction_info_unknown.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 0, "err": {"id": 405, "message": "transaction not found"}, "data": ""}})
    w("grow/approve_ok.json", {"_source": SRC_GROW, "status": 200, "json": {"status": 1, "err": "", "data": ""}})
    w("grow/token_charge_ok.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 1, "err": "", "data": {"transactionId": "145222220", "transactionToken": "d79e09e5d4g20c41ihz8473f0h6h6h6973",
                                         "statusCode": "2", "sum": "350", "asmachta": "0312245", "cardSuffix": "1177"}}})
    w("grow/token_charge_declined.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 0, "err": {"id": 6, "message": "הכרטיס נדחה"}, "data": ""}})
    w("grow/refund_ok.json", {"_source": SRC_GROW, "status": 200, "json": {
        "status": 1, "err": "", "data": {"transactionId": "145333330"}}})


# ---- Morning (Green Invoice) ----------------------------------------------------------------
SRC_MORNING = ("Written from Morning (Green Invoice) public API reference as summarised on developers.morning.co and from "
               "remembered field names (POST /account/token, POST /documents, type 305). UNVERIFIED against a live or "
               "sandbox account; ids are invented.")


def morning() -> None:
    w("morning/token_ok.json", {"_source": SRC_MORNING, "status": 200, "json": {"token": "fixture.jwt.value", "expires": 4102444800}})
    w("morning/token_bad_key.json", {"_source": SRC_MORNING, "status": 401, "json": {"errorCode": 401, "errorMessage": "Invalid API key"}})
    w("morning/document_ok.json", {"_source": SRC_MORNING, "status": 201, "json": {
        "id": "5f3c2b1a-0000-4000-8000-fixture00001", "number": 10021, "signed": True, "lang": "he",
        "url": {"origin": "https://files.greeninvoice.co.il/fixture/10021.pdf",
                "he": "https://files.greeninvoice.co.il/fixture/10021-he.pdf",
                "en": "https://files.greeninvoice.co.il/fixture/10021-en.pdf"}}})
    w("morning/document_error.json", {"_source": SRC_MORNING, "status": 400, "json": {
        "errorCode": 1012, "errorMessage": "client name is required"}})


# ---- Twilio ---------------------------------------------------------------------------------
SRC_TW = ("Written from Twilio's public documentation (Programmable Voice: Calls resource, TwiML <Gather>/<Play>, webhook "
          "security), December 2026. Not recorded from a live account; SIDs are invented and deliberately not in "
          "Twilio's real format.")


def twilio() -> None:
    w("twilio/create_call_ok.json", {"_source": SRC_TW, "status": 201, "json": {
        "sid": "CAfixture0000000000000000000000001", "status": "queued", "to": "+972521111111", "from": "+97233741234",
        "direction": "outbound-api", "api_version": "2010-04-01"}})
    w("twilio/create_call_error.json", {"_source": SRC_TW, "status": 400, "json": {
        "code": 21211, "message": "The 'To' number is not a valid phone number.",
        "more_info": "https://www.twilio.com/docs/errors/21211", "status": 400}})
    w("twilio/callback_digit.json", {"_source": SRC_TW, "form": {
        "CallSid": "CAfixture0000000000000000000000001", "AccountSid": "ACfixture", "To": "+972521111111",
        "From": "+97233741234", "CallStatus": "in-progress", "Direction": "outbound-api", "Digits": "1",
        "ApiVersion": "2010-04-01"}})
    w("twilio/callback_no_answer.json", {"_source": SRC_TW, "form": {
        "CallSid": "CAfixture0000000000000000000000002", "AccountSid": "ACfixture", "To": "+972521111111",
        "From": "+97233741234", "CallStatus": "no-answer", "Direction": "outbound-api", "ApiVersion": "2010-04-01",
        "CallDuration": "0"}})


# ---- Anthropic ------------------------------------------------------------------------------
SRC_AN = ("Written from Anthropic's Messages API documentation (the response shape of /v1/messages; the claude-api skill "
          "bundled with Claude Code, cached 2026-11-03). Not recorded from a live key; ids are invented.")
USAGE = {"input_tokens": 412, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2890, "output_tokens": 96}


def message(content: list, stop: str = "end_turn", **extra) -> dict:
    return {"id": "msg_fixture01", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": USAGE, **extra}


def anthropic() -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "EqQBFIXTURE"}
    w("anthropic/tool_use.json", {"_source": SRC_AN, "status": 200, "json": message(
        [thinking, {"type": "tool_use", "id": "toolu_fixture01", "name": "get_my_balance", "input": {}}], "tool_use")})
    w("anthropic/text_after_tool.json", {"_source": SRC_AN, "status": 200, "json": message(
        [thinking, {"type": "text", "text": "היתרה לתשלום: 350.00 ₪"}])})
    w("anthropic/text_plain.json", {"_source": SRC_AN, "status": 200, "json": message(
        [{"type": "text", "text": "שלום! אני העוזר האוטומטי של הבניין. במה אפשר לעזור?"}])})
    w("anthropic/text_unsure.json", {"_source": SRC_AN, "status": 200, "json": message(
        [{"type": "text", "text": "מצטער, לא הבנתי את הבקשה. אפשר לנסח שוב?"}])})
    w("anthropic/refusal.json", {"_source": SRC_AN, "status": 200, "json": message(
        [], "refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": None})})
    w("anthropic/max_tokens.json", {"_source": SRC_AN, "status": 200, "json": message(
        [thinking, {"type": "text", "text": "היתרה שלך היא"}], "max_tokens")})
    w("anthropic/vendor_quote.json", {"_source": SRC_AN, "status": 200, "json": message(
        [{"type": "tool_use", "id": "toolu_fixture02", "name": "record_vendor_reply",
          "input": {"intent": "quote", "amount": 1200, "vat": "included", "date": None, "time": None, "warranty": None,
                    "clear": True}}], "tool_use")})
    w("anthropic/overloaded.json", {"_source": SRC_AN, "status": 529, "json": {
        "type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}})


if __name__ == "__main__":
    whatsapp()
    grow()
    morning()
    twilio()
    anthropic()
    print(len(list(F.rglob("*.json"))), "fixture files written to", F)
