"""The WhatsApp conversation with a vendor (plan 4.4 steps 4, 6-8; 4.5 step 5).

Registered as the events.on_vendor_message handler. A vendor's message is matched to one
open item of that vendor, found in the database (never in the message alone):

    emergency   an emergency call that is waiting for this vendor's answer
    eta         an emergency this vendor accepted, no arrival time yet
    quote       a quote that was requested from this vendor
    schedule    a work order that has no agreed date yet
    work        a scheduled job: waiting for "arrived" / "done"
    invoice     a finished job with no invoice yet

When the vendor has several, the message's own "קריאה 12" decides; otherwise an emergency
first, then the item this vendor was last written to about (`vendor_contact` events).
With no open item the handler returns False and package 4 hands the message to the owner.

What is deterministic and what uses the model:
  * emergency answers ("1", "בדרך", "לא יכול"), "done", "arrived", refusals, "נציג",
    "הסר כוננות" and invoices are handled by fixed rules, so the emergency path works
    with the LLM provider switched off (acceptance criterion 6);
  * a price or a date in free text is extracted through LLMProvider.run_turn with one
    tool (`record_vendor_reply`). What comes back is validated here: the amount must be a
    number that appears in the vendor's text, in a sane range; the date must be in the
    near future. A clear result is recorded and echoed back to the vendor in full, so a
    misreading is visible at once; anything unclear becomes a clarifying question, and
    after MAX_UNCLEAR of them the conversation goes to the owner;
  * if the provider fails, the same deterministic parser that drives MockLLM is used.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.adapters.base import InboundMessage
from app.adapters.mock_llm import MockLLM, Rule
from app.agent import conversation as conv_mod
from app.agent import handoff
from app.billing import common
from app.core.config import get_settings
from app.core.models import (
    Building,
    BuildingVendor,
    Conversation,
    EmergencyDispatch,
    Message,
    Quote,
    QuoteStatus,
    Ticket,
    TicketStatus,
    Vendor,
)
from app.core.timeutil import (
    ensure_utc,
    format_date,
    format_datetime,
    local_to_utc,
    local_today,
    to_local,
    utcnow,
)
from app.dispatch import completion, emergency, notify, quote_parse, quotes, tickets, triage
from app.dispatch import texts as T

log = logging.getLogger(__name__)
PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "vendor_system.md"
SEPARATOR = "\n---\n"
TOOL_NAME = "record_vendor_reply"
MAX_UNCLEAR = 2
DEFAULT_VISIT_TIME = time(8, 0)

REPLY_TOOL = {
    "name": TOOL_NAME,
    "description": ("רישום מה שבעל המקצוע כתב בהודעה אחת: הצעת מחיר, מועד הגעה, דיווח סיום או סירוב. "
                    "ממלאים רק מה שכתוב במפורש בהודעה. אם משהו אינו ברור או חסר, clear=false."),
    "strict": True,
    "input_schema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "intent": {"type": "string", "enum": ["quote", "schedule", "done", "decline", "other"]},
            "amount_ils": {"type": ["number", "null"], "description": "המחיר בשקלים כפי שנכתב, בלי חישוב מע\"מ"},
            "vat": {"type": "string", "enum": ["included", "excluded", "unknown"]},
            "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "time": {"type": ["string", "null"], "description": "HH:MM"},
            "warranty": {"type": ["string", "null"]},
            "clear": {"type": "boolean"},
        },
        "required": ["intent", "amount_ils", "vat", "date", "time", "warranty", "clear"],
    },
}

EMERGENCY_YES = ("1", "מאשר", "מאשרת", "אישור", "בדרך", "יוצא", "יוצאת", "מגיע", "מגיעה", "קיבלתי", "אוקיי", "אוקי", "ok", "כן")
EMERGENCY_NO = ("2", "לא יכול", "לא יכולה", "לא זמין", "לא זמינה", "לא פנוי", "לא פנויה", "לא אגיע", "לא מגיע", "לא")
DONE_WORDS = ("בוצע", "בוצעה", "סיימתי", "סיימנו", "הסתיים", "הסתיימה", "טופל", "טופלה", "תוקן", "תוקנה", "גמרתי",
              "העבודה הושלמה", "הושלם", "done")
ARRIVED_WORDS = ("הגעתי", "הגענו", "אני במקום", "אנחנו במקום", "התחלתי", "התחלנו", "אני בבניין")
DECLINE_WORDS = ("לא רלוונטי", "לא מעוניין", "לא מעוניינת", "לא מתאים לי", "לא יכול", "לא יכולה", "לא אוכל", "לא עושה",
                 "לא מבצע", "לא בתחום שלי", "מוותר", "לא פנוי", "לא זמין")
HUMAN_WORDS = ("נציג", "בן אדם", "בנאדם")
INVOICE_WORDS = ("חשבונית", "קבלה", "חשבון", "invoice")
_TICKET_REF = re.compile(r"(?:קריאה|פנייה|פניה|הזמנה|#)\s*(?:מספר|מס'?)?\s*#?\s*(\d+)")


@dataclass
class Item:
    kind: str
    ticket: Ticket
    quote: Quote | None = None
    last_contact: datetime | None = None


# ----------------------------------------------------------------------------
# Which open item does the vendor mean
# ----------------------------------------------------------------------------
def _last_contact(db: Session, ticket: Ticket, vendor: Vendor) -> datetime | None:
    for event in reversed(tickets.events_of(db, ticket.id, "vendor_contact")):
        if (event.data_json or {}).get("vendor_id") == vendor.id:
            return ensure_utc(event.at)
    return None


def open_items(db: Session, vendor: Vendor) -> list[Item]:
    items: list[Item] = []
    for ticket in emergency.waiting_for(db, vendor.id):
        items.append(Item("emergency", ticket, last_contact=_last_contact(db, ticket, vendor)))
    for quote in db.scalars(select(Quote).where(Quote.vendor_id == vendor.id,
                                                Quote.status.in_([QuoteStatus.REQUESTED, QuoteStatus.RECEIVED]))):
        ticket = db.get(Ticket, quote.ticket_id)
        if ticket.status in tickets.FINAL or tickets.stage(db, ticket) not in (TicketStatus.AWAITING_QUOTES,
                                                                               TicketStatus.AWAITING_APPROVAL):
            continue
        kind = "quote" if quote.status == QuoteStatus.REQUESTED else "quote_fix"
        items.append(Item(kind, ticket, quote, _last_contact(db, ticket, vendor)))
    for ticket in db.scalars(select(Ticket).where(Ticket.assigned_vendor_id == vendor.id,
                                                  Ticket.status.notin_(tickets.FINAL))):
        current = tickets.stage(db, ticket)
        if current == TicketStatus.ASSIGNED:
            kind = "eta" if tickets.is_emergency(ticket) else "schedule"
        elif current in (TicketStatus.SCHEDULED, TicketStatus.IN_PROGRESS):
            kind = "work"
        elif current in (TicketStatus.DONE_BY_VENDOR, TicketStatus.VERIFIED):
            event = completion.invoice_event(db, ticket)
            complete = event is not None and (event.data_json or {}).get("amount_agorot")
            if not completion.needs_invoice(db, ticket) or complete:
                continue
            kind = "invoice"
        else:
            continue
        items.append(Item(kind, ticket, last_contact=_last_contact(db, ticket, vendor)))
    return items


_PRIORITY = {"emergency": 0, "eta": 1, "quote": 2, "schedule": 2, "work": 2, "invoice": 2, "quote_fix": 3}


def pick(items: list[Item], text: str) -> Item | None:
    if not items:
        return None
    found = _TICKET_REF.search(text or "")
    if found:
        named = [i for i in items if i.ticket.id == int(found.group(1))]
        if named:
            return sorted(named, key=lambda i: _PRIORITY[i.kind])[0]
    epoch = datetime.min.replace(tzinfo=utcnow().tzinfo)
    return sorted(items, key=lambda i: (_PRIORITY[i.kind], -(i.last_contact or epoch).timestamp(), -i.ticket.id))[0]


# ----------------------------------------------------------------------------
# Extraction (the only use of the model in this package)
# ----------------------------------------------------------------------------
@lru_cache
def _prompt_body() -> str:
    text = PROMPT_FILE.read_text(encoding="utf-8")
    return text.split(SEPARATOR, 1)[1].strip() if SEPARATOR in text else text.strip()


def compose_system_prompt() -> str:
    """Static: no vendor, ticket or resident data. The same text for every call."""
    return _prompt_body().replace("{{brand_name}}", get_settings().BRAND_NAME)


def _user_content(text: str, expect: str, today: date) -> str:
    return (f"<context>\ntoday: {today.isoformat()}\nweekday: {today.strftime('%A')}\nexpect: {expect}\n</context>\n"
            f"<vendor_message>\n{text}\n</vendor_message>")


def _vendor_text(content: str) -> tuple[str, date, str]:
    body = re.search(r"<vendor_message>\n(.*)\n</vendor_message>", content, re.DOTALL)
    today = re.search(r"today: (\d{4}-\d{2}-\d{2})", content)
    expect = re.search(r"expect: (\w+)", content)
    return (body.group(1) if body else content, date.fromisoformat(today.group(1)) if today else local_today(),
            expect.group(1) if expect else "quote")


def arguments_from_parser(content: str, history: list[dict] | None = None) -> dict:
    """The deterministic reading, in the shape of the tool's arguments (MockLLM's rule)."""
    text, today, expect = _vendor_text(content)
    parsed = quote_parse.parse_reply(text, today)
    if expect == "schedule":
        intent, clear = "schedule", parsed.eta_date is not None
    else:
        intent, clear = "quote", parsed.clear
    return {"intent": intent,
            "amount_ils": parsed.amount_agorot / 100 if parsed.amount_agorot is not None else None,
            "vat": parsed.vat, "date": parsed.eta_date.isoformat() if parsed.eta_date else None,
            "time": parsed.eta_time.strftime("%H:%M") if parsed.eta_time else None,
            "warranty": parsed.warranty_text, "clear": clear}


def _llm():
    llm = factory.get_llm()
    if isinstance(llm, MockLLM) and not getattr(llm, "_dispatch_rule_added", False):
        # MockLLM is rule based: this rule fires only when the vendor tool is offered (never for residents).
        llm.add_rule(Rule(keywords=("",), whole_word=False, tool=TOOL_NAME, args_ctx=arguments_from_parser))
        llm._dispatch_rule_added = True
    return llm


@dataclass
class Extracted:
    intent: str = "other"
    amount_agorot: int | None = None
    vat: str = "unknown"
    eta_date: date | None = None
    eta_time: time | None = None
    warranty_text: str | None = None
    clear: bool = False
    source: str = "llm"                      # llm | parser (provider failed)
    problems: tuple[str, ...] = ()


def _validated(arguments: dict, text: str, today: date) -> Extracted:
    """Never trust the model's arguments: check types, ranges and that the amount is a
    number the vendor actually wrote."""
    out = Extracted(intent=arguments.get("intent") if arguments.get("intent") in
                    ("quote", "schedule", "done", "decline", "other") else "other")
    problems: list[str] = []
    amount = arguments.get("amount_ils")
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        agorot = int(round(float(amount) * 100))
        written = quote_parse.numbers_in(text)
        if not quotes.MIN_QUOTE_AGOROT <= agorot <= quotes.MAX_QUOTE_AGOROT:
            problems.append("amount_out_of_range")
        elif written and agorot not in written:
            problems.append("amount_not_in_text")
        else:
            out.amount_agorot = agorot
    out.vat = arguments.get("vat") if arguments.get("vat") in ("included", "excluded") else "unknown"
    try:
        day = date.fromisoformat(arguments["date"]) if arguments.get("date") else None
    except (TypeError, ValueError):
        day = None
    if day is not None and 0 <= (day - today).days <= quote_parse.MAX_ETA_DAYS:
        out.eta_date = day
    elif day is not None:
        problems.append("date_out_of_range")
    try:
        out.eta_time = time.fromisoformat(arguments["time"]) if arguments.get("time") else None
    except (TypeError, ValueError):
        out.eta_time = None
    warranty = arguments.get("warranty")
    out.warranty_text = warranty.strip()[:300] if isinstance(warranty, str) and warranty.strip() else None
    out.clear = bool(arguments.get("clear")) and not problems
    out.problems = tuple(problems)
    return out


def extract(db: Session, text: str, expect: str, today: date | None = None) -> Extracted:
    """Read a price / a date out of the vendor's text. expect: 'quote' or 'schedule'."""
    today = today or local_today()
    content = _user_content(text, expect, today)
    try:
        turn = _llm().run_turn(compose_system_prompt(), [{"role": "user", "content": content}], [REPLY_TOOL])
    except Exception as exc:  # noqa: BLE001 - any provider failure: fall back to the deterministic parser
        log.warning("vendor reply extraction: LLM failed (%s); using the parser", type(exc).__name__)
        handoff.alert_owner(db, "llm_failure", f"תקלה במודל השפה בזמן קריאת הודעה מבעל מקצוע ({type(exc).__name__}). "
                            "ההודעה נקראה בכללים קבועים.", dedupe_key=f"llm_failure:{to_local(utcnow()):%Y-%m-%dT%H}")
        result = _validated(arguments_from_parser(content), text, today)
        result.source = "parser"
        return result
    call = next((c for c in turn.tool_calls if c.name == TOOL_NAME), None)
    if call is None:
        return Extracted(intent="other", clear=False)
    result = _validated(call.arguments or {}, text, today)
    if not turn.confident:
        result.clear = False
    return result


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def _has(text: str, phrases: tuple[str, ...]) -> bool:
    plain = " " + " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split()) + " "
    return any(f" {phrase} " in plain for phrase in phrases)


def _reply(db: Session, conversation: Conversation, vendor: Vendor, text: str, *, emergency_: bool = False) -> None:
    conv_mod.reply(db, conversation, vendor.phone_e164, text, emergency=emergency_)


def _unclear_count(db: Session, ticket: Ticket, vendor: Vendor) -> int:
    count = 0
    for event in reversed(tickets.events_of(db, ticket.id)):
        if event.type == "vendor_unclear" and (event.data_json or {}).get("vendor_id") == vendor.id:
            count += 1
        elif event.type in ("quote_received", "scheduled") and event.actor == f"vendor:{vendor.id}":
            break
    return count


def _to_owner(db: Session, conversation: Conversation, vendor: Vendor, ticket: Ticket | None, text: str, why: str) -> None:
    sender = conv_mod.identify(db, vendor.phone_e164)
    handoff.request(db, conversation, sender, reason="vendor_message",
                    summary=f"{vendor.name}" + (f", קריאה {ticket.id}" if ticket else "") + f" ({why}): {text}"[:900])


# ----------------------------------------------------------------------------
# Handlers per item kind
# ----------------------------------------------------------------------------
def _handle_emergency(db: Session, item: Item, vendor: Vendor, conversation: Conversation, text: str) -> None:
    ticket = item.ticket
    if _has(text, EMERGENCY_NO) and not _has(text, ("בדרך", "מגיע", "מגיעה", "יוצא", "יוצאת")):
        emergency.decline(db, ticket, vendor, channel="whatsapp")
        _reply(db, conversation, vendor, T.EMERGENCY_DECLINED_ACK, emergency_=True)
        return
    if _has(text, EMERGENCY_YES):
        minutes = quote_parse.parse_minutes(text)
        accepted = emergency.accept(db, ticket, vendor, channel="whatsapp", eta_minutes=minutes)
        _reply(db, conversation, vendor,
               T.emergency_accepted_ack(ticket.id, asked_eta=minutes is None) if accepted else T.EMERGENCY_ALREADY_TAKEN,
               emergency_=True)
        return
    _reply(db, conversation, vendor, T.emergency_how_to_answer(ticket.id), emergency_=True)


def _handle_eta(db: Session, item: Item, vendor: Vendor, conversation: Conversation, text: str) -> bool:
    minutes = quote_parse.parse_minutes(text)
    if minutes is None:
        return False
    emergency.set_eta(db, item.ticket, minutes)
    _reply(db, conversation, vendor, T.eta_ack(minutes), emergency_=True)
    return True


def _handle_done(db: Session, item: Item, vendor: Vendor, conversation: Conversation, inbound: InboundMessage) -> None:
    ticket = item.ticket
    photo = inbound.media_path if conv_mod.media_kind(inbound.media_path) == "image" else None
    has_reporter = bool(tickets.reporters(db, ticket))
    completion.mark_done(db, ticket, vendor, photo=photo, note=inbound.text or "")
    _reply(db, conversation, vendor, T.done_ack(ticket.id, needs_invoice=completion.needs_invoice(db, ticket),
                                                 has_invoice=completion.invoice_event(db, ticket) is not None,
                                                 has_reporter=has_reporter),
           emergency_=tickets.is_emergency(ticket))


def _handle_invoice_file(db: Session, item: Item, vendor: Vendor, conversation: Conversation, message: Message,
                         inbound: InboundMessage) -> None:
    ticket = item.ticket
    text = inbound.text or ""
    amount, problems = quote_parse.parse_amount(text) if text.strip() else (None, ["no_amount"])
    if problems:
        amount = None
    if amount is None and triage.assignment_basis(db, ticket) == "quote":
        amount = ticket.approved_agorot                       # the price that was quoted and approved
    completion.record_invoice(db, ticket, vendor, file_path=inbound.media_path, amount_agorot=amount,
                              invoice_number=quote_parse.parse_invoice_number(text), message_id=message.id)
    _reply(db, conversation, vendor, T.invoice_ack(ticket.id, common.ils(amount) if amount else None))


def _handle_invoice_amount(db: Session, item: Item, vendor: Vendor, conversation: Conversation, text: str) -> bool:
    event = completion.invoice_event(db, item.ticket)
    if event is None or (event.data_json or {}).get("amount_agorot"):
        return False
    amount, problems = quote_parse.parse_amount(text)
    if amount is None or "several_amounts" in problems:
        _reply(db, conversation, vendor, T.INVOICE_ASK_AMOUNT)
        return True
    completion.set_invoice_amount(db, item.ticket, amount)
    _reply(db, conversation, vendor, T.invoice_ack(item.ticket.id, common.ils(amount)))
    return True


def _handle_quote(db: Session, item: Item, vendor: Vendor, conversation: Conversation, message: Message, text: str) -> None:
    ticket, quote = item.ticket, item.quote
    result = extract(db, text, "quote")
    if result.clear and result.amount_agorot is not None and result.vat != "unknown":
        quotes.record(db, quote, amount_agorot=result.amount_agorot, includes_vat=result.vat == "included",
                      eta_date=result.eta_date, warranty_text=result.warranty_text, raw_message_id=message.id)
        _reply(db, conversation, vendor, T.quote_recorded(
            ticket.id, common.ils(result.amount_agorot), result.vat == "included", common.ils(quotes.gross_agorot(quote)),
            format_date(result.eta_date) if result.eta_date else None, result.warranty_text))
        return
    if item.kind == "quote_fix":
        _reply(db, conversation, vendor, T.quote_fix_unclear(ticket.id))
        return
    tickets.add_event(db, ticket, "vendor_unclear", {"vendor_id": vendor.id, "about": "quote", "text": text[:500],
                                                     "amount_agorot": result.amount_agorot, "vat": result.vat,
                                                     "problems": list(result.problems), "source": result.source},
                      f"vendor:{vendor.id}")
    if _unclear_count(db, ticket, vendor) > MAX_UNCLEAR:
        _to_owner(db, conversation, vendor, ticket, text, "הצעת מחיר לא ברורה")
        _reply(db, conversation, vendor, T.UNCLEAR_TO_HUMAN)
        return
    _reply(db, conversation, vendor, T.quote_clarify(ticket.id, has_amount=result.amount_agorot is not None,
                                                      amount_ils=common.ils(result.amount_agorot) if result.amount_agorot else None,
                                                      has_vat=result.vat != "unknown"))


def _handle_schedule(db: Session, item: Item, vendor: Vendor, conversation: Conversation, text: str) -> None:
    ticket = item.ticket
    result = extract(db, text, "schedule")
    if result.eta_date is None:
        tickets.add_event(db, ticket, "vendor_unclear", {"vendor_id": vendor.id, "about": "schedule", "text": text[:500]},
                          f"vendor:{vendor.id}")
        if _unclear_count(db, ticket, vendor) > MAX_UNCLEAR:
            _to_owner(db, conversation, vendor, ticket, text, "מועד לא ברור")
            _reply(db, conversation, vendor, T.UNCLEAR_TO_HUMAN)
        else:
            _reply(db, conversation, vendor, T.schedule_clarify(ticket.id))
        return
    when_text = set_schedule(db, ticket, vendor, result.eta_date, result.eta_time)
    _reply(db, conversation, vendor, T.schedule_ack(ticket.id, when_text))


def set_schedule(db: Session, ticket: Ticket, vendor: Vendor, day: date, hour: time | None) -> str:
    """Record the agreed visit, tell the reporters, and return the visit as Hebrew text."""
    ticket.scheduled_for = local_to_utc(day, hour or DEFAULT_VISIT_TIME)
    when_text = format_datetime(ticket.scheduled_for) if hour else f"{T.weekday_date(day)}"
    data = {"vendor_id": vendor.id, "date": day.isoformat(), "time": hour.strftime("%H:%M") if hour else None,
            "time_known": hour is not None, "when_text": when_text}
    if tickets.stage(db, ticket) == TicketStatus.SCHEDULED:
        tickets.add_event(db, ticket, "rescheduled", data, f"vendor:{vendor.id}")
    else:
        tickets.transition(db, ticket, TicketStatus.SCHEDULED, actor=f"vendor:{vendor.id}", data=data)
    building = db.get(Building, ticket.building_id)
    notify.to_reporters(db, ticket, notify.T_VISIT_CONFIRMATION,
                        lambda person: T.visit_confirmation(person.full_name, building.address, vendor.name, when_text,
                                                            tickets.summary(ticket), ticket.id),
                        {"building_address": building.address, "vendor_name": vendor.name, "visit_time": when_text,
                         "work_text": tickets.summary(ticket)})
    return when_text


def _decline_work(db: Session, item: Item, vendor: Vendor, conversation: Conversation, text: str) -> None:
    ticket = item.ticket
    building = db.get(Building, ticket.building_id)
    if item.kind in ("quote", "quote_fix"):
        if item.quote.status == QuoteStatus.REQUESTED:
            quotes.mark_no_response(db, item.quote, "declined")
        _reply(db, conversation, vendor, T.DECLINE_ACK)
        return
    tickets.add_event(db, ticket, "vendor_declined", {"vendor_id": vendor.id, "text": text[:500]}, f"vendor:{vendor.id}")
    ticket.assigned_vendor_id = None
    ticket.scheduled_for = None
    tickets.move(db, ticket, TicketStatus.TRIAGED, actor=f"vendor:{vendor.id}", data={"reason": "vendor_declined"})
    if tickets.escalate(db, ticket, "vendor_declined"):
        notify.to_owner(db, "ticket_needs_owner", T.owner_vendor_declined(ticket.id, building.address, vendor.name),
                        building_id=building.id, detail={"ticket_id": ticket.id, "vendor_id": vendor.id})
    _reply(db, conversation, vendor, T.DECLINE_ACK)


def _stop_on_call(db: Session, vendor: Vendor, conversation: Conversation) -> None:
    """ "הסר כוננות" (vendor terms 6.6): the vendor is no longer called for emergencies."""
    links = list(db.scalars(select(BuildingVendor).where(BuildingVendor.vendor_id == vendor.id,
                                                         BuildingVendor.is_on_call.is_(True))))
    for link in links:
        link.is_on_call = False
    notify.to_owner(db, "vendor_left_on_call", T.owner_vendor_left_on_call(vendor.name, len(links)),
                    detail={"vendor_id": vendor.id, "building_ids": [link.building_id for link in links]})
    _reply(db, conversation, vendor, T.ON_CALL_REMOVED)


def _is_on_call_somewhere(db: Session, vendor: Vendor) -> bool:
    called = db.scalar(select(EmergencyDispatch.id).where(EmergencyDispatch.vendor_id == vendor.id).limit(1)) is not None
    linked = db.scalar(select(BuildingVendor.id).where(BuildingVendor.vendor_id == vendor.id,
                                                       BuildingVendor.is_on_call.is_(True)).limit(1)) is not None
    return called or linked


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------
def handle(db: Session, vendor: Vendor, conversation: Conversation, message: Message, inbound: InboundMessage) -> bool:
    """events.on_vendor_message handler. True = handled (a reply was sent)."""
    text = (inbound.text or "").strip()
    if _has(text, ("הסר כוננות", "הסירו כוננות", "להסיר כוננות")) and _is_on_call_somewhere(db, vendor):
        _stop_on_call(db, vendor, conversation)
        return True
    items = open_items(db, vendor)
    item = pick(items, text)
    if item is None:
        return False                                   # nothing open: package 4 hands the message to the owner
    ticket = item.ticket
    has_file = conv_mod.media_kind(inbound.media_path) in ("image", "file")

    if item.kind == "emergency":
        _handle_emergency(db, item, vendor, conversation, text)
        return True
    if _has(text, HUMAN_WORDS):
        _to_owner(db, conversation, vendor, ticket, text, "ביקש נציג")
        _reply(db, conversation, vendor, T.VENDOR_HUMAN_ACK)
        return True
    if item.kind == "eta" and _handle_eta(db, item, vendor, conversation, text):
        return True

    said_done = _has(text, DONE_WORDS)
    if item.kind in ("eta", "schedule", "work") and said_done:
        _handle_done(db, item, vendor, conversation, inbound)
        return True
    if item.kind in ("eta", "schedule", "work") and _has(text, ARRIVED_WORDS):
        tickets.move(db, ticket, TicketStatus.IN_PROGRESS, actor=f"vendor:{vendor.id}")
        _reply(db, conversation, vendor, T.arrived_ack(ticket.id), emergency_=tickets.is_emergency(ticket))
        return True
    if has_file:
        looks_like_invoice = (conv_mod.media_kind(inbound.media_path) == "file" or _has(text, INVOICE_WORDS)
                              or item.kind == "invoice")
        if looks_like_invoice and completion.needs_invoice(db, ticket) and item.kind in ("invoice", "work", "schedule", "eta"):
            _handle_invoice_file(db, item, vendor, conversation, message, inbound)
            return True
        tickets.add_event(db, ticket, "vendor_photo", {"media_path": inbound.media_path, "text": text[:500]},
                          f"vendor:{vendor.id}")
        if not text:
            _reply(db, conversation, vendor, T.photo_saved(ticket.id))
            return True
    if item.kind == "invoice":
        if _handle_invoice_amount(db, item, vendor, conversation, text):
            return True
        _reply(db, conversation, vendor, T.invoice_request(ticket.id))
        return True
    if _has(text, DECLINE_WORDS):
        _decline_work(db, item, vendor, conversation, text)
        return True
    if item.kind in ("quote", "quote_fix"):
        _handle_quote(db, item, vendor, conversation, message, text)
        return True
    if item.kind in ("schedule", "work"):
        if item.kind == "work" and quote_parse.parse_date(text, local_today()) is None:
            _reply(db, conversation, vendor, T.work_hint(ticket.id))
            return True
        _handle_schedule(db, item, vendor, conversation, text)
        return True
    _reply(db, conversation, vendor, T.eta_hint(ticket.id), emergency_=True)      # kind == "eta", nothing understood
    return True
