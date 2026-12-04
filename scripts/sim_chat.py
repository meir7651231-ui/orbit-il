"""Chat with the WhatsApp agent in the terminal, as a resident, a committee member, a
vendor or an unknown number. Everything is local: mock providers, no network.

    make seed
    python scripts/sim_chat.py --as 0501234567          # demo: owner of units 1-2, committee chair
    python scripts/sim_chat.py --as 050-1234613         # demo: owner of unit 5
    python scripts/sim_chat.py --as 0559999999          # a number nobody registered
    echo "מה היתרה שלי?" | python scripts/sim_chat.py --as 0501234613     # non-interactive

Each line you type is injected exactly like a message from the WhatsApp webhook; the
replies are read from the outbox. Commands:
    /img <path> [text]     send a photo (any file path; nothing is uploaded), with optional text
    /voice                 send a voice note
    /who                   show how the system identifies this number
    /state                 show the conversation state and handoff status
    /quit
Options: --db <sqlite file> uses another database (default: the app database, var/app.db);
--llm-down makes the mock model fail, to see the fallback.
"""
from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Terminal chat with the resident agent (mock providers).")
    parser.add_argument("--as", dest="phone", required=True, help="the phone number you are writing from")
    parser.add_argument("--db", help="SQLite file to use instead of the app database")
    parser.add_argument("--llm-down", action="store_true", help="simulate a failure of the LLM provider")
    args = parser.parse_args()
    os.environ["PROVIDER_MODE"] = "mock"
    if args.db:
        os.environ["DATABASE_URL"] = f"sqlite:///{Path(args.db).resolve()}"

    from sqlalchemy import select

    import app.main  # noqa: F401  (loads the extension modules, which register the agent's hook)
    from app.adapters import factory
    from app.agent import conversation as conv_mod
    from app.core import webhooks
    from app.core.db import create_all, session_scope
    from app.core.models import Conversation, Outbox
    from app.core.phones import InvalidPhone, normalize_phone
    from app.core.timeutil import utcnow

    try:
        phone = normalize_phone(args.phone)
    except InvalidPhone:
        print(f"'{args.phone}' is not a valid Israeli phone number", file=sys.stderr)
        return 2
    create_all()
    if args.llm_down:
        factory.get_llm().fail = True

    def describe() -> str:
        with session_scope() as db:
            sender = conv_mod.identify(db, phone)
            name = sender.person.full_name if sender.person else "-"
            units = ", ".join(sender.unit_numbers) or "-"
            return (f"{phone}: {sender.kind}; name: {name}; units: {units}; "
                    f"committee of buildings: {sender.committee_building_ids or '-'}")

    def send(text: str, media_path: str | None = None) -> None:
        with session_scope() as db:
            last_id = db.scalar(select(Outbox.id).order_by(Outbox.id.desc()).limit(1)) or 0
            webhooks.process_whatsapp_payload(db, {"messages": [{
                "from_phone": phone, "text": text, "media_path": media_path,
                "provider_message_id": f"sim_{uuid.uuid4().hex[:16]}", "received_at": utcnow().isoformat()}]})
            db.flush()
            rows = db.scalars(select(Outbox).where(Outbox.id > last_id).order_by(Outbox.id)).all()
            for row in rows:
                payload = row.payload_json or {}
                body = payload.get("body") or (payload.get("params") or {}).get("text") or payload.get("caption") or ""
                if row.kind.value == "document":
                    body = f"[קובץ: {payload.get('file_path')}] {body}"
                target = "bot" if row.to_phone == phone else f"bot -> {row.to_phone}"
                print(f"\n[{target}] {body}\n")

    interactive = sys.stdin.isatty()
    print(describe())
    if interactive:
        print("Type a message and press Enter. /quit to leave.")
    while True:
        try:
            line = input("> " if interactive else "")
        except EOFError:
            break
        line = line.strip()
        if not line:
            continue
        if not interactive:
            print(f"> {line}")
        if line in ("/quit", "/exit"):
            break
        if line == "/who":
            print(describe())
        elif line == "/state":
            with session_scope() as db:
                conversation = db.scalars(select(Conversation).where(Conversation.phone_e164 == phone)).first()
                print({"handoff": conversation.handoff_status.value, "state": conversation.state_json} if conversation else "-")
        elif line.startswith("/img"):
            parts = line.split(maxsplit=2)
            if len(parts) < 2:
                print("usage: /img <path> [text]")
                continue
            send(parts[2] if len(parts) > 2 else "", parts[1])
        elif line == "/voice":
            send("", "voice-note.ogg")
        else:
            send(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
