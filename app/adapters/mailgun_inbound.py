"""MailgunInboundEmail: the real InboundEmailProvider (package 10). Loaded only with
PROVIDER_MODE=live. WRITTEN FROM THE PUBLIC DOCUMENTATION AND NEVER RUN AGAINST MAILGUN:
no account exists. Tested against fixtures I wrote from the documentation
(tests/adapters/fixtures/mailgun/).

Why Mailgun (docs/wp10-handoff.md has the comparison): a mainstream inbound-mail service
whose "Routes" forward each received message to a URL as an HTTP POST that is SIGNED
(HMAC-SHA256), with the attachments inside the same POST, so this application never calls
Mailgun and holds no API key of it, only the webhook signing key.

What the documentation says (documentation.mailgun.com, "Receive HTTP" and "Securing
webhooks", read on 4.12.2026):
  - a Route with the action forward("https://<host>/webhooks/inbound-email") makes Mailgun POST
    every message for the matching recipients to that URL: application/x-www-form-urlencoded,
    or multipart/form-data when the message has attachments;
  - fields: recipient, sender (SMTP MAIL FROM), from (the From header), subject, body-plain
    (always present), stripped-text, body-html, message-headers (the MIME headers as a JSON
    string, order preserved), attachment-count, attachment-1 ... attachment-N (files),
    timestamp, token (50 random characters), signature;
  - signature = hex(HMAC-SHA256(key = the account's "HTTP webhook signing key",
    message = timestamp + token)); the documentation suggests also checking that the
    timestamp is not too old and refusing a token seen before (both done: the timestamp here,
    the token in app.intake.webhook through the `jobs` table);
  - Mailgun treats 200 as delivered, 406 as "rejected, do not retry", and retries anything
    else for 8 hours (10, 15, 30 minutes, 1, 2, 4 hours).

NOT CONFIRMED by the pages read, and therefore handled defensively:
  - the exact shape of message-headers (taken as a JSON list of [name, value] pairs; a JSON
    object is accepted too);
  - the headers that carry the SPF and DKIM verdicts. This adapter reads X-Mailgun-Spf and
    X-Mailgun-Dkim-Check-Result, which Mailgun is known to add, and falls back to the standard
    Authentication-Results / Received-SPF headers. When none is found the verdict is None and
    the message is quarantined ("the sender could not be verified"): closed by default.
    CHECK ON THE FIRST REAL MESSAGE (runbook chapter 10).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime

from app.adapters.base import EmailAttachment, InboundEmail
from app.core.auth import safe_equal
from app.core.config import get_settings
from app.core.timeutil import utcnow

_AUTH_RESULT = re.compile(r"\b(spf|dkim)\s*=\s*([a-z]+)", re.I)


def signature(signing_key: str, timestamp: str, token: str) -> str:
    return hmac.new(signing_key.encode("utf-8"), f"{timestamp}{token}".encode(), hashlib.sha256).hexdigest()


def parse_headers(raw: object) -> list[tuple[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return []
    if isinstance(raw, dict):
        return [(str(k), str(v)) for k, v in raw.items()]
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, list | tuple) and len(item) == 2:
            out.append((str(item[0]), str(item[1])))
    return out


def _verdicts(headers: list[tuple[str, str]]) -> tuple[str | None, str | None]:
    spf = dkim = None
    for name, value in headers:
        key = name.lower()
        if key == "x-mailgun-spf":
            spf = value.strip().lower()
        elif key == "x-mailgun-dkim-check-result":
            dkim = value.strip().lower()
    for name, value in headers:
        key = name.lower()
        if key == "authentication-results":
            for kind, verdict in _AUTH_RESULT.findall(value):
                if kind.lower() == "spf" and spf is None:
                    spf = verdict.lower()
                if kind.lower() == "dkim" and dkim is None:
                    dkim = verdict.lower()
        elif key == "received-spf" and spf is None:
            spf = value.strip().split(" ", 1)[0].lower() or None
    return spf, dkim


def _our_recipient(recipients: str) -> str:
    """A message may be addressed to several recipients: the one at our inbound domain is ours."""
    domain = "@" + get_settings().INBOUND_EMAIL_DOMAIN.strip().lower()
    parts = [part.strip() for part in recipients.split(",") if part.strip()]
    for part in parts:
        if domain != "@" and part.lower().endswith(domain):
            return part
    return parts[0] if parts else ""


class MailgunInboundEmail:
    def verify_webhook(self, fields: dict) -> bool:
        """True only for a POST that Mailgun signed with our signing key, recently."""
        settings = get_settings()
        key = settings.INBOUND_EMAIL_SIGNING_KEY
        timestamp, token = str(fields.get("timestamp") or ""), str(fields.get("token") or "")
        provided = str(fields.get("signature") or "").strip().lower()
        if not key or not timestamp.isdigit() or not token or not provided:
            return False
        if not safe_equal(signature(key, timestamp, token), provided):
            return False
        age = abs(utcnow().timestamp() - int(timestamp))
        return age <= settings.INBOUND_EMAIL_TIMESTAMP_TOLERANCE_SECONDS

    @staticmethod
    def replay_token(fields: dict) -> str:
        """What must never be accepted twice (the documentation's advice on replays)."""
        return hashlib.sha256(str(fields.get("token") or "").encode("utf-8")).hexdigest()

    def parse_webhook(self, fields: dict, attachments: list[EmailAttachment]) -> InboundEmail:
        recipient = str(fields.get("recipient") or "").strip()
        if not recipient:
            raise ValueError("recipient is required")
        headers = parse_headers(fields.get("message-headers"))
        by_name = {name.lower(): value for name, value in reversed(headers)}
        spf, dkim = _verdicts(headers)
        message_id = (by_name.get("message-id") or str(fields.get("Message-Id") or "")).strip()
        if not message_id:                       # no Message-Id header: the signed token is unique per delivery
            message_id = f"mailgun-{self.replay_token(fields)[:40]}"
        timestamp = str(fields.get("timestamp") or "")
        received = datetime.fromtimestamp(int(timestamp), UTC) if timestamp.isdigit() else utcnow()
        return InboundEmail(
            provider_message_id=message_id[:300], recipient=_our_recipient(recipient),
            envelope_sender=str(fields.get("sender") or ""), from_header=str(fields.get("from") or by_name.get("from") or ""),
            subject=str(fields.get("subject") or ""), text=str(fields.get("body-plain") or fields.get("stripped-text") or ""),
            received_at=received, attachments=list(attachments), spf=spf, dkim=dkim, headers=headers)
