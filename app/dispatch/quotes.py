"""Quotes (plan 4.4 steps 3-5): asking vendors, recording structured answers, the 24 / 48
hour follow-up, the comparison with a reasoned recommendation, and the PDF for the
committee.

All amounts are compared INCLUDING VAT: a quote given "plus VAT" is grossed up by
VAT_RATE_PCT in integer arithmetic (gross_agorot). The row itself keeps what the vendor
said (amount_agorot, includes_vat).

When every requested quote is in (received, or marked no_response), evaluate() decides:
  nothing received             the ticket is escalated and the owner is told;
  cheapest > quotes limit      and fewer than three vendors were asked: more are asked;
  cheapest <= instant limit    no approval is needed: the cheapest vendor gets the order;
  otherwise                    the comparison goes to the committee for approval.

Recommendation (deterministic, recommend()): the lowest price including VAT. A quote up to
CLOSE_PRICE_PCT percent dearer wins instead when its vendor's rating is higher by
RATING_EDGE or more. Ties: earlier date, higher rating, lower quote id. The reason is
written out in Hebrew for the committee; the committee may choose any received quote.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common
from app.billing.expenses import VAT_RATE_PCT
from app.core import audit, documents, files
from app.core.models import Building, Quote, QuoteStatus, Ticket, TicketStatus, Vendor
from app.core.timeutil import ensure_utc, format_date, utcnow
from app.dispatch import notify, tickets, triage, vendor_quality
from app.dispatch import texts as T

REMINDER_AFTER = timedelta(hours=24)
NO_RESPONSE_AFTER = timedelta(hours=48)
CLOSE_PRICE_PCT = 10
RATING_EDGE = 1.0
MIN_QUOTE_AGOROT = 1_000              # 10 NIS: below this a "price" is a misread number
MAX_QUOTE_AGOROT = 100_000_000        # 1,000,000 NIS
ANSWERED = (QuoteStatus.RECEIVED, QuoteStatus.CHOSEN, QuoteStatus.REJECTED)


def gross_agorot(quote: Quote) -> int | None:
    """The quote including VAT."""
    if quote.amount_agorot is None:
        return None
    if quote.includes_vat is False:
        return common.div_half_up(quote.amount_agorot * (100 + VAT_RATE_PCT), 100)
    return quote.amount_agorot


def of_ticket(db: Session, ticket_id: int) -> list[Quote]:
    return list(db.scalars(select(Quote).where(Quote.ticket_id == ticket_id).order_by(Quote.id)))


def _wanted(db: Session, ticket: Ticket) -> int:
    event = tickets.last_event(db, ticket.id, "quotes_requested")
    return int((event.data_json or {}).get("wanted", 1)) if event else 1


# ----------------------------------------------------------------------------
# Asking
# ----------------------------------------------------------------------------
def request_quotes(db: Session, ticket: Ticket, vendors: list[Vendor], *, wanted: int = 1,
                   actor: str = "system") -> list[Quote]:
    """Ask each vendor for a price and a date (once per vendor and ticket) and move the
    ticket to awaiting_quotes. With wanted=3 and fewer vendors available the owner is told."""
    building = db.get(Building, ticket.building_id)
    existing = {q.vendor_id for q in of_ticket(db, ticket.id)}
    created: list[Quote] = []
    for vendor in vendors:
        if vendor is None or vendor.id in existing:
            continue
        quote = Quote(ticket_id=ticket.id, vendor_id=vendor.id, status=QuoteStatus.REQUESTED)
        db.add(quote)
        db.flush()
        created.append(quote)
        existing.add(vendor.id)
        pictures = tickets.photos(db, ticket)[:triage.MAX_PHOTOS_TO_VENDOR]
        text = T.quote_request(vendor.name, ticket.id, building.address, building.city, tickets.summary(ticket, 300),
                               len(pictures))
        notify.to_vendor(db, vendor, notify.T_QUOTE_REQUEST, text,
                         {"vendor_name": vendor.name, "ticket_id": ticket.id,
                          "building_address": f"{building.address}, {building.city}",
                          "work_text": tickets.summary(ticket, 300)},
                         building_id=building.id, ticket=ticket, about="quote_request")
        for path in pictures:
            notify.document_to_vendor(db, vendor, path, T.photo_caption(ticket.id), building_id=building.id)
    tickets.add_event(db, ticket, "quotes_requested", {"vendor_ids": [q.vendor_id for q in created], "wanted": wanted,
                                                       "asked_total": len(existing)}, actor)
    tickets.move(db, ticket, TicketStatus.AWAITING_QUOTES, actor=actor)
    if wanted > len(existing):
        notify.to_owner(db, "fewer_quotes_than_required",
                        T.owner_fewer_vendors(ticket.id, building.address, len(existing), wanted),
                        building_id=building.id, detail={"ticket_id": ticket.id, "asked": len(existing), "wanted": wanted},
                        dedupe_key=f"fewer_quotes:{ticket.id}")
    return created


def add_vendor_to_request(db: Session, ticket_id: int, vendor_id: int, by_person_id: int) -> Quote:
    """The committee adds a vendor of its own to a request for quotes (obstacle 10)."""
    ticket = tickets.get(db, ticket_id)
    if not common.is_committee_approver(db, ticket.building_id, by_person_id):
        raise PermissionError("only a committee member of this building who may approve can add a vendor")
    if tickets.stage(db, ticket) not in (TicketStatus.AWAITING_QUOTES, TicketStatus.AWAITING_APPROVAL, TicketStatus.TRIAGED):
        raise ValueError("quotes can be added only before the work is ordered")
    vendor = db.get(Vendor, vendor_id)
    if vendor is None or not vendor_quality.is_eligible(vendor):
        raise ValueError("the vendor is not active or its licence / insurance has expired")
    created = request_quotes(db, ticket, [vendor], wanted=_wanted(db, ticket), actor=f"person:{by_person_id}")
    if not created:
        raise ValueError("this vendor was already asked")
    audit.record(db, action="quote_vendor_added", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=f"person:{by_person_id}", after={"vendor_id": vendor_id})
    return created[0]


# ----------------------------------------------------------------------------
# Recording
# ----------------------------------------------------------------------------
def record(db: Session, quote: Quote, *, amount_agorot: int, includes_vat: bool, eta_date: date | None = None,
           warranty_text: str | None = None, raw_message_id: int | None = None) -> Quote:
    """Store the structured quote. Also used when the vendor corrects a quote that was
    already recorded (as long as none was chosen)."""
    if not isinstance(amount_agorot, int) or not MIN_QUOTE_AGOROT <= amount_agorot <= MAX_QUOTE_AGOROT:
        raise ValueError("quote amount out of range")
    if quote.status in (QuoteStatus.CHOSEN, QuoteStatus.REJECTED):
        raise ValueError("the quote was already decided")
    corrected = quote.status == QuoteStatus.RECEIVED
    quote.amount_agorot, quote.includes_vat = amount_agorot, bool(includes_vat)
    quote.eta_date, quote.warranty_text = eta_date, (warranty_text or None) and warranty_text[:300]
    quote.raw_message_id = raw_message_id
    quote.status = QuoteStatus.RECEIVED
    ticket = db.get(Ticket, quote.ticket_id)
    tickets.add_event(db, ticket, "quote_received", {
        "quote_id": quote.id, "vendor_id": quote.vendor_id, "amount_agorot": amount_agorot, "includes_vat": bool(includes_vat),
        "gross_agorot": gross_agorot(quote), "eta_date": eta_date.isoformat() if eta_date else None,
        "corrected": corrected}, f"vendor:{quote.vendor_id}")
    db.flush()
    evaluate(db, ticket)
    return quote


def mark_no_response(db: Session, quote: Quote, reason: str = "timeout") -> None:
    """48 hours with no answer, or the vendor said they will not quote."""
    if quote.status != QuoteStatus.REQUESTED:
        return
    quote.status = QuoteStatus.NO_RESPONSE
    ticket = db.get(Ticket, quote.ticket_id)
    vendor = db.get(Vendor, quote.vendor_id)
    tickets.add_event(db, ticket, "quote_no_response", {"quote_id": quote.id, "vendor_id": quote.vendor_id, "reason": reason})
    db.flush()
    if reason == "timeout":
        vendor_quality.update_rating(db, vendor.id)
        last_two = db.scalars(select(Quote.status).where(Quote.vendor_id == quote.vendor_id,
                                                         Quote.status != QuoteStatus.REQUESTED)
                              .order_by(Quote.id.desc()).limit(2)).all()
        if len(last_two) == 2 and all(s == QuoteStatus.NO_RESPONSE for s in last_two):
            notify.to_owner(db, "vendor_unresponsive", T.owner_vendor_unresponsive(vendor.name, ticket.id),
                            building_id=ticket.building_id, detail={"vendor_id": vendor.id, "ticket_id": ticket.id},
                            dedupe_key=f"vendor_unresponsive:{vendor.id}:{quote.id}")
    evaluate(db, ticket)


# ----------------------------------------------------------------------------
# Evaluation, comparison, recommendation
# ----------------------------------------------------------------------------
def evaluate(db: Session, ticket: Ticket) -> str:
    """Called whenever a quote changes. Returns what happened: 'waiting', 'escalated',
    'asked_more', 'assigned', 'approval_requested' or 'not_awaiting'."""
    from app.dispatch import approvals

    current = tickets.stage(db, ticket)
    if current == TicketStatus.AWAITING_APPROVAL and ticket.status != TicketStatus.ESCALATED:
        approvals.request(db, ticket, resend=True)           # a corrected quote: the committee gets the new figures
        return "approval_requested"
    if current != TicketStatus.AWAITING_QUOTES:
        return "not_awaiting"
    all_quotes = of_ticket(db, ticket.id)
    if any(q.status == QuoteStatus.REQUESTED for q in all_quotes):
        return "waiting"
    received = [q for q in all_quotes if q.status == QuoteStatus.RECEIVED]
    building = db.get(Building, ticket.building_id)
    if not received:
        if tickets.escalate(db, ticket, "no_quotes"):
            notify.to_owner(db, "ticket_needs_owner", T.owner_no_quotes(ticket.id, building.address, tickets.summary(ticket)),
                            building_id=building.id, detail={"ticket_id": ticket.id, "reason": "no_quotes"})
        return "escalated"
    cheapest = min(gross_agorot(q) for q in received)
    if cheapest > building.quotes_limit_agorot and len(all_quotes) < triage.QUOTES_WANTED:
        more = triage.eligible_vendors(db, building.id, ticket.category, ticket=ticket, wider=True,
                                       limit=triage.QUOTES_WANTED - len(all_quotes),
                                       exclude={q.vendor_id for q in all_quotes})
        if request_quotes(db, ticket, more, wanted=triage.QUOTES_WANTED):
            return "asked_more"
    best = recommend(db, received)[0]
    if gross_agorot(best) <= triage.spending_limit(building, ticket):
        choose(db, ticket, best, approved_by_person_id=None)
        return "assigned"
    tickets.transition(db, ticket, TicketStatus.AWAITING_APPROVAL)
    approvals.request(db, ticket)
    return "approval_requested"


def _sort_key(db: Session, quote: Quote) -> tuple:
    vendor = db.get(Vendor, quote.vendor_id)
    return (gross_agorot(quote), quote.eta_date or date.max, -(vendor.rating or 0.0), quote.id)


def recommend(db: Session, received: list[Quote]) -> tuple[Quote, str]:
    """(recommended quote, reason in Hebrew). `received` must not be empty."""
    ordered = sorted(received, key=lambda q: _sort_key(db, q))
    cheapest = ordered[0]
    cheapest_vendor = db.get(Vendor, cheapest.vendor_id)
    if len(ordered) == 1:
        return cheapest, T.reason_single(cheapest_vendor.name)
    for other in ordered[1:]:
        vendor = db.get(Vendor, other.vendor_id)
        within = gross_agorot(other) * 100 <= gross_agorot(cheapest) * (100 + CLOSE_PRICE_PCT)
        if within and vendor.rating is not None and cheapest_vendor.rating is not None \
                and vendor.rating - cheapest_vendor.rating >= RATING_EDGE:
            return other, T.reason_better_rated(vendor.name, common.ils(gross_agorot(other) - gross_agorot(cheapest)),
                                                vendor.rating, cheapest_vendor.name, cheapest_vendor.rating)
    second = ordered[1]
    return cheapest, T.reason_cheapest(cheapest_vendor.name, common.ils(gross_agorot(second) - gross_agorot(cheapest)),
                                       tie=gross_agorot(second) == gross_agorot(cheapest))


def comparison(db: Session, ticket_id: int) -> dict:
    """The comparison table of a ticket (plan 4.4 step 5): every quote that was asked for,
    the recommended one and why. Amounts in agorot."""
    ticket = tickets.get(db, ticket_id)
    building = db.get(Building, ticket.building_id)
    rows, missing = [], []
    received: list[Quote] = []
    for quote in of_ticket(db, ticket_id):
        vendor = db.get(Vendor, quote.vendor_id)
        if quote.status in ANSWERED and quote.amount_agorot is not None:
            if quote.status != QuoteStatus.REJECTED:
                received.append(quote)
            rows.append({"quote_id": quote.id, "vendor_id": vendor.id, "vendor_name": vendor.name,
                         "amount_agorot": quote.amount_agorot, "includes_vat": quote.includes_vat,
                         "gross_agorot": gross_agorot(quote), "eta_date": quote.eta_date,
                         "warranty_text": quote.warranty_text, "rating": vendor.rating, "status": quote.status.value})
        else:
            missing.append({"quote_id": quote.id, "vendor_id": vendor.id, "vendor_name": vendor.name,
                            "status": quote.status.value})
    rows.sort(key=lambda r: (r["gross_agorot"], r["eta_date"] or date.max, r["quote_id"]))
    chosen = next((q for q in received if q.status == QuoteStatus.CHOSEN), None)
    open_quotes = [q for q in received if q.status == QuoteStatus.RECEIVED]
    recommended, reason = (chosen, T.REASON_CHOSEN) if chosen else (recommend(db, open_quotes) if open_quotes else (None, ""))
    wanted = _wanted(db, ticket)
    return {"ticket_id": ticket.id, "building_id": building.id, "building_address": building.address,
            "summary": tickets.summary(ticket, 200), "rows": rows, "not_received": missing,
            "recommended_quote_id": recommended.id if recommended else None, "reason_he": reason,
            "wanted": wanted, "received": len(rows), "fewer_than_wanted": len(rows) < wanted,
            "quotes_limit_agorot": building.quotes_limit_agorot, "instant_limit_agorot": building.instant_limit_agorot}


def comparison_text(data: dict) -> str:
    """The comparison as WhatsApp text for the committee."""
    lines = []
    for row in data["rows"]:
        mark = " (מומלצת)" if row["quote_id"] == data["recommended_quote_id"] else ""
        lines.append(T.quote_line(row["quote_id"], row["vendor_name"], common.ils(row["gross_agorot"]),
                                  format_date(row["eta_date"]) if row["eta_date"] else None, row["warranty_text"],
                                  row["rating"]) + mark)
    for row in data["not_received"]:
        lines.append(T.quote_missing_line(row["vendor_name"], row["status"]))
    return "\n".join(lines)


def comparison_pdf(db: Session, ticket_id: int) -> str:
    """Render the comparison as a PDF for the committee and return its storage key."""
    data = comparison(db, ticket_id)
    headers = ["הצעה", "בעל מקצוע", "מחיר כולל מע\"מ (₪)", "כפי שנמסר", "מועד ביצוע", "אחריות", "דירוג קודם"]
    table_rows = []
    for row in data["rows"]:
        said = f"{common.ils(row['amount_agorot'])} " + ("כולל מע\"מ" if row["includes_vat"] else "לפני מע\"מ")
        table_rows.append([
            f"{row['quote_id']}" + (" ★" if row["quote_id"] == data["recommended_quote_id"] else ""), row["vendor_name"],
            common.ils(row["gross_agorot"]), said, format_date(row["eta_date"]) if row["eta_date"] else "לא נמסר",
            row["warranty_text"] or "לא נמסרה", f"{row['rating']:.1f}" if row["rating"] is not None else "אין עדיין"])
    body = [f"<h1>השוואת הצעות מחיר: קריאה מספר {data['ticket_id']}</h1>",
            f"<p>{escape(data['building_address'])}. {escape(data['summary'])}.</p>",
            common.html_table(headers, table_rows)]
    if data["not_received"]:
        names = ", ".join(escape(r["vendor_name"]) for r in data["not_received"])
        body.append(f"<p>לא התקבלה הצעה מ: {names}.</p>")
    if data["fewer_than_wanted"]:
        body.append(f"<p>התקבלו {data['received']} הצעות מתוך {data['wanted']} שנדרשות לסכום הזה.</p>")
    body.append(f"<h2>המלצה</h2><p>{escape(data['reason_he'])}</p>")
    body.append(f"<p>{escape(T.COMPARISON_FOOTER)}</p>")
    pdf = documents.html_to_pdf("".join(body), title=f"השוואת הצעות מחיר, קריאה {ticket_id}")
    key = files.building_key(data["building_id"], "quotes", f"ticket-{ticket_id}-quotes.pdf")
    files.get_storage().save(key, pdf)
    ticket = tickets.get(db, ticket_id)
    tickets.add_event(db, ticket, "comparison_pdf", {"file_path": key, "recommended_quote_id": data["recommended_quote_id"]})
    return key


def choose(db: Session, ticket: Ticket, quote: Quote, *, approved_by_person_id: int | None,
           actor: str = "system") -> Ticket:
    """Mark one quote as chosen, the other received ones as rejected, and order the work
    at the quoted price (including VAT)."""
    if quote.ticket_id != ticket.id or quote.status not in (QuoteStatus.RECEIVED, QuoteStatus.CHOSEN):
        raise ValueError("this quote cannot be chosen")
    vendor = db.get(Vendor, quote.vendor_id)
    amount = gross_agorot(quote)
    ticket_before = ticket.status
    result = triage.assign(db, ticket, vendor, approved_agorot=amount, basis="quote",
                           approved_by_person_id=approved_by_person_id, actor=actor)
    for other in of_ticket(db, ticket.id):
        if other.id == quote.id:
            other.status = QuoteStatus.CHOSEN
        elif other.status == QuoteStatus.RECEIVED:
            other.status = QuoteStatus.REJECTED
        elif other.status == QuoteStatus.REQUESTED:
            mark_requested_closed(db, other)
    tickets.add_event(db, ticket, "quote_chosen", {"quote_id": quote.id, "vendor_id": vendor.id, "gross_agorot": amount,
                                                   "approved_by_person_id": approved_by_person_id,
                                                   "from": ticket_before.value}, actor)
    return result


def mark_requested_closed(db: Session, quote: Quote) -> None:
    """A request still open when another quote was chosen: closed quietly (not the vendor's fault)."""
    quote.status = QuoteStatus.NO_RESPONSE
    ticket = db.get(Ticket, quote.ticket_id)
    tickets.add_event(db, ticket, "quote_no_response", {"quote_id": quote.id, "vendor_id": quote.vendor_id,
                                                        "reason": "closed_other_chosen"})


# ----------------------------------------------------------------------------
# Follow-up (job quote_followups, hourly)
# ----------------------------------------------------------------------------
def _requested_at(db: Session, quote: Quote) -> datetime | None:
    """When the request actually reached the vendor's WhatsApp; None while it still waits
    for the sending window."""
    ticket = db.get(Ticket, quote.ticket_id)
    if not any(quote.vendor_id == (e.data_json or {}).get("vendor_id") and (e.data_json or {}).get("about") == "quote_request"
               for e in tickets.events_of(db, ticket.id, "vendor_contact")):
        return ensure_utc(quote.created_at)                  # a quote row that was not asked for through this module
    return notify.contact_sent_at(db, ticket, quote.vendor_id, "quote_request")


def followups(db: Session, now: datetime | None = None) -> dict:
    """Reminder after 24 hours, "no response" after 48 (plan 4.4 step 4), counted from the
    moment the request was actually sent to the vendor."""
    now = ensure_utc(now or utcnow())
    reminded = closed = 0
    for quote in db.scalars(select(Quote).where(Quote.status == QuoteStatus.REQUESTED).order_by(Quote.id)):
        ticket = db.get(Ticket, quote.ticket_id)
        if ticket.status in tickets.FINAL or tickets.stage(db, ticket) != TicketStatus.AWAITING_QUOTES:
            continue
        requested_at = _requested_at(db, quote)
        if requested_at is None:
            continue
        age = now - requested_at
        if age >= NO_RESPONSE_AFTER:
            mark_no_response(db, quote, "timeout")
            closed += 1
        elif age >= REMINDER_AFTER:
            already = any((e.data_json or {}).get("quote_id") == quote.id
                          for e in tickets.events_of(db, ticket.id, "quote_reminder"))
            if already:
                continue
            vendor = db.get(Vendor, quote.vendor_id)
            notify.to_vendor(db, vendor, notify.T_QUOTE_REMINDER, T.quote_reminder(vendor.name, ticket.id, tickets.summary(ticket)),
                             {"vendor_name": vendor.name, "ticket_id": ticket.id, "work_text": tickets.summary(ticket)},
                             building_id=ticket.building_id, ticket=ticket, about="quote_reminder")
            tickets.add_event(db, ticket, "quote_reminder", {"quote_id": quote.id, "vendor_id": vendor.id})
            reminded += 1
    return {"reminded": reminded, "no_response": closed}
