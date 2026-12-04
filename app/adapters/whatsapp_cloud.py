"""WhatsAppCloudMessaging: the real MessagingProvider, straight on Meta's WhatsApp Cloud API
(plan 5.1: no middleman, one number for the whole company). Loaded only with PROVIDER_MODE=live.

What it does, per Meta's public documentation (see 08-golive/runbook.md for what could not be
confirmed without an account):

    send_text       POST {base}/{version}/{phone-number-id}/messages   type=text
    send_template   same endpoint, type=template, NAMED parameters. The wording and the
                    variables of every template come from app/agent/templates/whatsapp_templates.json,
                    the file that is submitted to Meta; only the variables of the template are sent
                    (params["text"], the complete Hebrew text the mock shows, is not).
    send_document   POST .../media (multipart upload), then type=document with the media id

The 24-hour rule (plan 2.7 finding 41). Outside 24 hours from the recipient's last message
Meta accepts only approved templates. The callers do not know about the window, so:
    - a free text that Meta refuses with error 131047 is sent again as the template
      `service_message`; a document as `document_delivery` (document header + its title);
    - the dashboard login code (recognised by app.core.auth.LOGIN_CODE_RE) always goes out
      as the authentication template `login_code`.
    parse_webhook   entry[].changes[].value.messages[] -> InboundMessage. Text, quick-reply
                    buttons ("approve:quote:7"), interactive replies, and media (downloaded into
                    file storage; media_path is the storage key).
    parse_statuses  entry[].changes[].value.statuses[] -> (provider_message_id, status)

Webhook security (app.core.webhooks calls these two):
    verify_webhook  X-Hub-Signature-256: "sha256=" + HMAC-SHA256(app secret, raw body)
    verify_subscription  the GET handshake: hub.mode=subscribe, hub.verify_token, hub.challenge

No secret is ever logged; an error keeps Meta's error code and message only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from app.adapters import _http
from app.adapters._http import HttpTransport, ProviderError
from app.adapters.base import InboundMessage
from app.core.auth import safe_equal
from app.core.config import get_settings
from app.core.timeutil import utcnow

log = logging.getLogger(__name__)
TEMPLATES_FILE = Path(__file__).resolve().parents[1] / "agent" / "templates" / "whatsapp_templates.json"
_VAR = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
MAX_TEXT = 4096                       # WhatsApp's limit for a text body
MAX_PARAM = 1024                      # a template parameter
MEDIA_TYPES = ("image", "document", "audio", "video", "sticker")
# Meta error codes that mean "outside the 24-hour window: only a template may be sent".
REENGAGEMENT_CODES = {"131047"}
FALLBACK_TEXT_TEMPLATE = "service_message"
FALLBACK_DOCUMENT_TEMPLATE = "document_delivery"
LOGIN_TEMPLATE = "login_code"


class TemplateError(ProviderError):
    """The template is unknown here, or a variable of its approved wording has no value."""


@lru_cache
def template_catalog() -> dict[str, dict]:
    """name -> {"language", "variables": [..], "buttons": bool}, from the file submitted to Meta."""
    data = json.loads(TEMPLATES_FILE.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for item in data["templates"] + data.get("authentication_templates", []):
        variables: list[str] = []
        for component in item.get("components", []):
            if component.get("type") == "BODY":
                for name in _VAR.findall(component.get("text", "")):
                    if name not in variables:
                        variables.append(name)
        out[item["name"]] = {"language": item.get("language") or data.get("language", "he"), "variables": variables}
    return out


def template_variables(name: str) -> list[str]:
    try:
        return list(template_catalog()[name]["variables"])
    except KeyError as exc:
        raise TemplateError(f"template {name!r} is not in whatsapp_templates.json") from exc


def _clean_param(value: object) -> str:
    """A template parameter may not hold newlines, tabs or 4+ consecutive spaces (Meta rule)."""
    text = re.sub(r"\s*[\r\n\t]+\s*", " | ", str(value)).strip(" |")
    return re.sub(r" {4,}", "   ", text)[:MAX_PARAM] or "-"


def wa_number(phone: str) -> str:
    """Our E.164 "+9725..." -> the digits WhatsApp uses."""
    return re.sub(r"\D", "", phone)


class WhatsAppCloudMessaging:
    def __init__(self, transport: HttpTransport | None = None) -> None:
        self.transport = transport or _http.default_transport()

    # -- configuration -----------------------------------------------------------------
    @staticmethod
    def _settings():
        return get_settings()

    def _base(self) -> str:
        s = self._settings()
        if not s.WHATSAPP_ACCESS_TOKEN or not s.WHATSAPP_PHONE_NUMBER_ID:
            raise ProviderError("WhatsApp is not configured: WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID are required")
        return f"{s.WHATSAPP_API_BASE.rstrip('/')}/{s.WHATSAPP_GRAPH_VERSION}"

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._settings().WHATSAPP_ACCESS_TOKEN}"}

    # -- sending -----------------------------------------------------------------------
    def _check(self, response: _http.HttpResponse, what: str) -> dict:
        data = response.json() if response.body else {}
        if response.ok and isinstance(data, dict) and "error" not in data:
            return data
        error = (data or {}).get("error", {}) if isinstance(data, dict) else {}
        code = error.get("code")
        message = str(error.get("message") or f"HTTP {response.status}")[:300]
        raise ProviderError(f"WhatsApp {what} failed: {message}", status=response.status,
                            code=str(code) if code is not None else None)

    def _send(self, to: str, message: dict) -> str:
        body, headers = _http.json_body({"messaging_product": "whatsapp", "recipient_type": "individual",
                                         "to": wa_number(to), **message})
        url = f"{self._base()}/{self._settings().WHATSAPP_PHONE_NUMBER_ID}/messages"
        data = self._check(self.transport.request("POST", url, headers={**self._auth(), **headers}, body=body), "send")
        try:
            return str(data["messages"][0]["id"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("WhatsApp send: the answer has no message id") from exc

    def send_text(self, to: str, body: str) -> str:
        from app.core.auth import LOGIN_CODE_RE

        code = LOGIN_CODE_RE.match(body)
        if code:
            return self._send_login_code(to, code.group(1))
        try:
            return self._send(to, {"type": "text", "text": {"preview_url": False, "body": body[:MAX_TEXT]}})
        except ProviderError as exc:
            if exc.code not in REENGAGEMENT_CODES:
                raise
            return self.send_template(to, FALLBACK_TEXT_TEMPLATE, {"message_text": body})

    def _send_login_code(self, to: str, code: str) -> str:
        """Meta's authentication template: the code in the body and in the copy-code button."""
        components = [{"type": "body", "parameters": [{"type": "text", "text": code}]},
                      {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]}]
        return self._send(to, {"type": "template", "template": {
            "name": LOGIN_TEMPLATE, "language": {"code": template_catalog()[LOGIN_TEMPLATE]["language"]},
            "components": components}})

    def template_parameters(self, template: str, params: dict) -> list[dict]:
        values = {"brand_name": self._settings().BRAND_NAME, "privacy_notice_url": self._settings().PRIVACY_NOTICE_URL,
                  **{k: v for k, v in (params or {}).items() if v is not None and v != ""}}
        names = template_variables(template)
        missing = [name for name in names if name not in values]
        if missing:
            raise TemplateError(f"template {template!r}: no value for {', '.join(missing)}")
        return [{"type": "text", "parameter_name": name, "text": _clean_param(values[name])} for name in names]

    def send_template(self, to: str, template: str, params: dict, *, header_document: dict | None = None) -> str:
        parameters = self.template_parameters(template, params)
        body: dict = {"name": template, "language": {"code": template_catalog()[template]["language"]}}
        components: list[dict] = []
        if header_document is not None:
            components.append({"type": "header", "parameters": [{"type": "document", "document": header_document}]})
        if parameters:
            components.append({"type": "body", "parameters": parameters})
        if components:
            body["components"] = components
        return self._send(to, {"type": "template", "template": body})

    def upload_media(self, filename: str, data: bytes, content_type: str) -> str:
        body, headers = _http.multipart_body({"messaging_product": "whatsapp", "type": content_type},
                                             {"file": (filename, data, content_type)})
        url = f"{self._base()}/{self._settings().WHATSAPP_PHONE_NUMBER_ID}/media"
        result = self._check(self.transport.request("POST", url, headers={**self._auth(), **headers}, body=body,
                                                    timeout=60.0), "media upload")
        return str(result["id"])

    def send_document(self, to: str, file_path: str, caption: str) -> str:
        from app.core import files

        data = files.get_storage().read(file_path)
        filename = Path(file_path).name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        media_id = self.upload_media(filename, data, content_type)
        kind = "image" if content_type.startswith("image/") else "document"
        media: dict = {"id": media_id}
        if caption:
            media["caption"] = caption[:1024]
        if kind == "document":
            media["filename"] = filename
        try:
            return self._send(to, {"type": kind, kind: media})
        except ProviderError as exc:
            if exc.code not in REENGAGEMENT_CODES:
                raise
            return self.send_template(to, FALLBACK_DOCUMENT_TEMPLATE, {"document_title": caption or filename},
                                      header_document={"id": media_id, "filename": filename})

    # -- receiving ---------------------------------------------------------------------
    @staticmethod
    def _values(payload: dict) -> list[dict]:
        out = []
        for entry in payload.get("entry") or []:
            for change in (entry or {}).get("changes") or []:
                value = (change or {}).get("value")
                if isinstance(value, dict) and (change.get("field") in (None, "messages")):
                    out.append(value)
        return out

    def download_media(self, media_id: str, kind: str) -> str | None:
        """Fetch an inbound media file into storage; returns the storage key (None on failure:
        the text of the message is still handled)."""
        from app.core import files

        try:
            meta = self._check(self.transport.request("GET", f"{self._base()}/{media_id}", headers=self._auth()),
                               "media lookup")
            response = self.transport.request("GET", str(meta["url"]), headers=self._auth(), timeout=60.0)
            if not response.ok:
                raise ProviderError(f"media download: HTTP {response.status}", status=response.status)
            mime = str(meta.get("mime_type") or "").split(";")[0].strip()
            suffix = {"audio/ogg": ".ogg", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime) \
                or mimetypes.guess_extension(mime) or {"image": ".jpg", "audio": ".ogg", "video": ".mp4"}.get(kind, ".bin")
            if len(response.body) > files.MAX_UPLOAD_BYTES:
                raise ProviderError("media file is too large")
            key = files.make_key("inbound", utcnow().strftime("%Y-%m"), filename=f"{kind}{suffix}")
            return files.get_storage().save(key, response.body) or key
        except Exception:  # noqa: BLE001 - a lost photo must not lose the message
            log.exception("could not fetch WhatsApp media %s", media_id)
            return None

    def _one(self, message: dict, value: dict) -> InboundMessage | None:
        sender = message.get("from") or next((c.get("wa_id") for c in value.get("contacts") or [] if c.get("wa_id")), None)
        message_id = message.get("id")
        if not sender or not message_id:
            # A sender without a phone number (username-only account) cannot be matched to a
            # resident: identification is by phone number only (plan 4.3 step 2).
            log.warning("WhatsApp message %s has no sender phone; skipped", message_id)
            return None
        kind = str(message.get("type") or "")
        text, media_path = "", None
        if kind == "text":
            text = str((message.get("text") or {}).get("body") or "")
        elif kind == "button":                              # quick-reply button of a template
            button = message.get("button") or {}
            text = str(button.get("payload") or button.get("text") or "")
        elif kind == "interactive":
            interactive = message.get("interactive") or {}
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            text = str(reply.get("id") or reply.get("title") or "")
        elif kind in MEDIA_TYPES:
            media = message.get(kind) or {}
            text = str(media.get("caption") or "")
            if media.get("id"):
                media_path = self.download_media(str(media["id"]), kind)
        elif kind == "location":
            location = message.get("location") or {}
            text = " ".join(str(location.get(k)) for k in ("name", "address") if location.get(k)) or "[מיקום]"
        elif kind == "reaction":
            return None                                     # an emoji on an old message is not a request
        else:
            text = ""                                       # unsupported / unknown: the agent asks to write text
        try:
            received = datetime.fromtimestamp(int(message.get("timestamp")), tz=UTC)
        except (TypeError, ValueError):
            received = utcnow()
        return InboundMessage(from_phone="+" + wa_number(str(sender)), text=text, media_path=media_path,
                              provider_message_id=str(message_id), received_at=received)

    def parse_webhook(self, payload: dict) -> list[InboundMessage]:
        out: list[InboundMessage] = []
        for value in self._values(payload):
            for message in value.get("messages") or []:
                inbound = self._one(message, value) if isinstance(message, dict) else None
                if inbound is not None:
                    out.append(inbound)
        return out

    def parse_statuses(self, payload: dict) -> list[tuple[str, str]]:
        out = []
        for value in self._values(payload):
            for status in value.get("statuses") or []:
                if isinstance(status, dict) and status.get("id") and status.get("status"):
                    out.append((str(status["id"]), str(status["status"])))
        return out

    # -- webhook security --------------------------------------------------------------
    def verify_webhook(self, headers: dict[str, str], body: bytes) -> bool:
        secret = self._settings().WHATSAPP_APP_SECRET
        provided = (headers.get("x-hub-signature-256") or "").strip()
        if not secret or not provided.startswith("sha256="):
            return False
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return safe_equal(expected, provided[7:].lower())

    def verify_subscription(self, query: dict[str, str]) -> str | None:
        """Meta's GET handshake. Returns the challenge to echo, or None to refuse."""
        token = self._settings().WHATSAPP_VERIFY_TOKEN
        if (token and query.get("hub.mode") == "subscribe"
                and safe_equal(str(query.get("hub.verify_token") or ""), token)):
            return str(query.get("hub.challenge") or "")
        return None
