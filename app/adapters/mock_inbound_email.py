"""MockInboundEmail: the inbound e-mail provider of development and tests (package 10).

POST /webhooks/inbound-email takes, in mock mode, a JSON object:

    {"message_id": "<abc@example>", "recipient": "<token>@in.example.co.il",
     "sender": "bounce@example.co.il", "from": "חברה <bills@example.co.il>",
     "subject": "...", "text": "...", "spf": "pass", "dkim": "pass",
     "attachments": [{"filename": "bill.pdf", "content_type": "application/pdf", "content_base64": "..."}]}

`spf` / `dkim` stand for what a real provider reports about the sender; left out, the
sender counts as NOT authenticated (the message is quarantined), exactly as in live mode.
"""
from __future__ import annotations

import base64
import binascii
import hashlib

from app.adapters.base import EmailAttachment, InboundEmail
from app.core.timeutil import utcnow


class MockInboundEmail:
    def parse_webhook(self, fields: dict, attachments: list[EmailAttachment]) -> InboundEmail:
        recipient = str(fields.get("recipient") or "").strip()
        if not recipient:
            raise ValueError("recipient is required")
        files = list(attachments)
        for item in fields.get("attachments") or []:
            if not isinstance(item, dict):
                raise ValueError("bad attachment")
            try:
                data = base64.b64decode(str(item.get("content_base64") or ""), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("attachment content is not base64") from exc
            files.append(EmailAttachment(str(item.get("filename") or "attachment"),
                                         str(item.get("content_type") or "application/octet-stream"), data))
        text = str(fields.get("text") or "")
        message_id = str(fields.get("message_id") or "").strip()
        if not message_id:
            digest = hashlib.sha256((recipient + str(fields.get("subject")) + text).encode("utf-8"))
            for file in files:
                digest.update(file.data)
            message_id = f"mock-{digest.hexdigest()[:32]}"
        sender = str(fields.get("sender") or fields.get("from") or "")
        return InboundEmail(
            provider_message_id=message_id[:300], recipient=recipient, envelope_sender=sender,
            from_header=str(fields.get("from") or sender), subject=str(fields.get("subject") or ""), text=text,
            received_at=utcnow(), attachments=files,
            spf=str(fields["spf"]).lower() if fields.get("spf") else None,
            dkim=str(fields["dkim"]).lower() if fields.get("dkim") else None)
