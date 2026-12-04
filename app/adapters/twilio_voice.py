"""TwilioVoice: the real VoiceProvider on Twilio Programmable Voice (plan 5.1).
Loaded only with PROVIDER_MODE=live.

ASYNCHRONOUS BY DESIGN (open issue 2 of docs/wp5-handoff.md). call_and_collect() is called
inside the transaction of the resident's webhook, or of the one-minute job. A call that waits
for the vendor to pick up would hold the resident's first answer for up to half a minute. So:

    call_and_collect(to, audio_key, timeout_sec)
        hands the "create call" request to a small thread pool and returns AT ONCE with
        CallResult(answered=False, digits=None): "no answer yet".
    Twilio then calls us back at POST /webhooks/voice (form data, X-Twilio-Signature):
        - when the vendor presses a key (the <Gather> action): Digits=1
        - when the call ends (StatusCallback): CallStatus=completed | no-answer | busy | failed
    app.core.webhooks turns that into {"call_id", "to", "answered", "digits"} and
    app.dispatch.emergency.on_voice_result() accepts or declines, exactly as with the mock.

The 5 / 10 / 15 minute escalation does not depend on the callback: if Twilio is down, or the
request never leaves, the timers move on to the next vendor and to the owner all the same.

The call plays the recording app/dispatch/static/audio/<audio_key>.mp3 (served publicly at
/media/audio/<audio_key>.mp3) twice and waits for one key.

Signature (Twilio's documented scheme): X-Twilio-Signature = Base64(HMAC-SHA1(auth token,
full URL + every POST field name and value, sorted by name)). The URL is the public one
(BASE_URL + path), because behind Render's proxy the request's own URL is the internal one.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import quoteattr

from app.adapters import _http
from app.adapters._http import HttpTransport, ProviderError
from app.adapters.base import CallResult
from app.core.auth import safe_equal
from app.core.config import get_settings

log = logging.getLogger(__name__)
ANSWERED_STATUSES = {"in-progress", "completed"}
TWIML_DONE = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
KEY_WAIT_SECONDS = 8


def public_url(path: str) -> str:
    return get_settings().BASE_URL.rstrip("/") + path


def call_twiml(audio_key: str) -> str:
    action = quoteattr(public_url("/webhooks/voice"))
    audio = public_url(f"/media/audio/{audio_key}.mp3")
    return ('<?xml version="1.0" encoding="UTF-8"?><Response>'
            f'<Gather input="dtmf" numDigits="1" timeout="{KEY_WAIT_SECONDS}" action={action} method="POST">'
            f'<Play loop="2">{audio}</Play></Gather><Hangup/></Response>')


def signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    data = url + "".join(f"{name}{params[name]}" for name in sorted(params))
    return base64.b64encode(hmac.new(auth_token.encode(), data.encode("utf-8"), hashlib.sha1).digest()).decode()


class TwilioVoice:
    def __init__(self, transport: HttpTransport | None = None, *, background: bool = True) -> None:
        self.transport = transport or _http.default_transport()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="twilio-call") if background else None
        self.started: list[dict] = []           # what was requested (diagnostics, tests); no secrets

    # -- interface -----------------------------------------------------------------------
    def call_and_collect(self, to: str, audio_key: str, timeout_sec: int) -> CallResult:
        s = get_settings()
        if not (s.TWILIO_ACCOUNT_SID and s.TWILIO_AUTH_TOKEN and s.TWILIO_FROM_NUMBER):
            raise ProviderError("Twilio is not configured: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER are required")
        if not audio_key.replace("_", "").isalnum():
            raise ValueError("bad audio key")
        fields = {"To": to, "From": s.TWILIO_FROM_NUMBER, "Twiml": call_twiml(audio_key),
                  "Timeout": max(5, min(int(timeout_sec), 60)),              # how long the phone rings
                  "StatusCallback": public_url("/webhooks/voice"), "StatusCallbackMethod": "POST",
                  "StatusCallbackEvent": "completed"}
        record = {"to": to, "audio_key": audio_key, "timeout_sec": timeout_sec, "sid": None, "error": None}
        self.started.append(record)
        if self._pool is None:
            self._create_call(fields, record)
        else:
            self._pool.submit(self._create_call, fields, record)
        return CallResult(answered=False, digits=None)       # the answer arrives at /webhooks/voice

    def _create_call(self, fields: dict, record: dict) -> None:
        """Runs outside the caller's transaction. Never raises: the escalation timers go on anyway."""
        s = get_settings()
        try:
            body, headers = _http.form_body(fields)
            basic = base64.b64encode(f"{s.TWILIO_ACCOUNT_SID}:{s.TWILIO_AUTH_TOKEN}".encode()).decode()
            url = f"{s.TWILIO_API_BASE.rstrip('/')}/2010-04-01/Accounts/{s.TWILIO_ACCOUNT_SID}/Calls.json"
            response = self.transport.request("POST", url, body=body, timeout=10.0,
                                              headers={**headers, "Authorization": f"Basic {basic}"})
            data = response.json()
            if not response.ok or not isinstance(data, dict) or not data.get("sid"):
                message = str((data or {}).get("message") or f"HTTP {response.status}")[:200] if isinstance(data, dict) else ""
                raise ProviderError(f"Twilio refused the call: {message}", status=response.status,
                                    code=str(data.get("code")) if isinstance(data, dict) and data.get("code") else None)
            record["sid"] = str(data["sid"])
        except Exception as exc:  # noqa: BLE001
            record["error"] = f"{type(exc).__name__}: {exc}"[:300]
            log.error("emergency call to %s could not be started: %s", fields.get("To"), record["error"])

    # -- hooks used by app.core.webhooks ---------------------------------------------------
    def verify_webhook(self, headers: dict[str, str], url: str, form: dict[str, str]) -> bool:
        token = get_settings().TWILIO_AUTH_TOKEN
        provided = (headers.get("x-twilio-signature") or "").strip()
        if not token or not provided:
            return False
        return safe_equal(signature(token, url, form), provided)

    @staticmethod
    def decode_webhook(form: dict[str, str]) -> dict:
        """Twilio's form -> the body app.core.webhooks understands."""
        digits = (form.get("Digits") or "").strip() or None
        status = (form.get("CallStatus") or "").strip().lower()
        sid = form.get("CallSid") or ""
        return {"call_id": f"{sid}:{'digits' if digits else 'status'}" if sid else None,
                "to": form.get("To") or form.get("Called"),
                "answered": bool(digits) or status in ANSWERED_STATUSES, "digits": digits}

    @staticmethod
    def webhook_response() -> tuple[str, str]:
        """What Twilio expects back from the <Gather> action: TwiML."""
        return TWIML_DONE, "text/xml; charset=utf-8"
