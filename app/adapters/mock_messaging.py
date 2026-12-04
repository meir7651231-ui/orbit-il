"""MockMessaging: nothing leaves the machine. Every send is appended to
var/outbox.jsonl and is visible in the `outbox` table.

Normal flow: app.core.messaging queues a row in `outbox` and its dispatcher calls
this provider; the dispatcher then marks that row as sent. If some code calls the
provider directly (not recommended), the mock inserts its own `sent` row so the
message still appears in the table.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar
from datetime import datetime

from app.adapters import _state
from app.adapters.base import InboundMessage
from app.core.timeutil import ensure_utc, utcnow

# Set by the core dispatcher while it delivers an existing outbox row.
dispatching_outbox_id: ContextVar[int | None] = ContextVar("dispatching_outbox_id", default=None)

OUTBOX_FILE = "outbox.jsonl"


class MockMessaging:
    def __init__(self) -> None:
        self.sent: list[dict] = []          # in-memory copy, handy in tests
        self.fail_next: int = 0             # make the next N sends raise (failure scenarios)

    # -- sending ---------------------------------------------------------------
    def _send(self, to: str, kind: str, payload: dict) -> str:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("mock messaging failure (scripted)")
        message_id = f"mockmsg_{uuid.uuid4().hex[:16]}"
        record = {"provider_message_id": message_id, "to": to, "kind": kind, "payload": payload,
                  "at": utcnow().isoformat(), "outbox_id": dispatching_outbox_id.get()}
        self.sent.append(record)
        _state.append_jsonl(OUTBOX_FILE, record)
        if dispatching_outbox_id.get() is None:
            self._record_direct(to, kind, payload, message_id)
        return message_id

    @staticmethod
    def _record_direct(to: str, kind: str, payload: dict, message_id: str) -> None:
        from app.core import db
        from app.core.models import Outbox, OutboxStatus

        try:
            with db.session_scope() as session:
                session.add(Outbox(to_phone=to, kind=kind, payload_json=payload, status=OutboxStatus.SENT,
                                   attempts=1, proactive=False, sent_at=utcnow(),
                                   provider_message_id=message_id))
        except Exception:  # noqa: BLE001 - the jsonl file already holds the record
            pass

    def send_text(self, to: str, body: str) -> str:
        return self._send(to, "text", {"body": body})

    def send_template(self, to: str, template: str, params: dict) -> str:
        return self._send(to, "template", {"template": template, "params": params})

    def send_document(self, to: str, file_path: str, caption: str) -> str:
        return self._send(to, "document", {"file_path": file_path, "caption": caption})

    # -- receiving -------------------------------------------------------------
    def parse_webhook(self, payload: dict) -> list[InboundMessage]:
        """Mock webhook format:
        {"messages": [{"from_phone": "+9725...", "text": "...", "media_path": null,
                       "provider_message_id": "abc", "received_at": "2027-01-01T10:00:00Z"}],
         "statuses": [{"provider_message_id": "...", "status": "delivered"}]}
        Statuses are handled by the webhook endpoint, not here.
        """
        out: list[InboundMessage] = []
        for m in payload.get("messages", []) or []:
            raw_at = m.get("received_at")
            received = ensure_utc(datetime.fromisoformat(raw_at.replace("Z", "+00:00"))) if raw_at else utcnow()
            out.append(InboundMessage(
                from_phone=str(m["from_phone"]),
                text=m.get("text") or "",
                media_path=m.get("media_path"),
                provider_message_id=str(m.get("provider_message_id") or f"mockin_{uuid.uuid4().hex[:16]}"),
                received_at=received,
            ))
        return out
