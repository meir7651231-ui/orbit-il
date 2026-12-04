"""Triage (plan 4.4 steps 2-3 and 6): is the fault covered by a service contract, what
will it probably cost, and which route do the building's limits allow.

Routes, decided by decide() from integers only:

  contract       a vendor has a service contract with the building for this trade that has
                 not ended: the work order goes straight to that vendor, no approval
                 (management agreement: running work under an existing contract needs none).
  instant        estimate <= buildings.instant_limit_agorot (default 500 NIS): the default
                 vendor of the trade gets a work order capped at the instant limit.
  one_quote      estimate between the limits, or no basis for an estimate: one quote from
                 the default vendor, then approval by a committee member.
  three_quotes   estimate > buildings.quotes_limit_agorot (default 3,000 NIS): quotes from
                 up to three vendors, comparison, approval.
  no_vendor      no eligible vendor for the trade (or the category is "other"): the owner
                 is alerted and the ticket is escalated.
  offboarding    the building is leaving (plan 4.8 step 3): no new commitment above the
                 instant limit; the owner is alerted and the ticket is escalated.

The estimate, most specific first: an amount the caller gives (a committee member or the
owner in the dashboard); an item of the default vendor's price list whose name appears in
the description, plus the visit fee; the median invoice of the building's last closed
tickets of the same category (at least HISTORY_MIN of them); the vendor's visit fee plus
one hour. No basis means "unknown", which takes the one_quote route: when in doubt, ask
for a price and for an approval rather than spend.

send_work_order() is the only place a work order leaves the system, and it refuses to
send one above the limit without tickets.approved_by_person_id (acceptance criterion 3).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.models import (
    Building,
    BuildingStatus,
    BuildingVendor,
    Expense,
    Person,
    Ticket,
    TicketStatus,
    Vendor,
)
from app.core.phones import format_phone_local
from app.core.timeutil import local_today
from app.dispatch import notify, tickets, vendor_quality
from app.dispatch import texts as T

CONTRACT = "contract"
INSTANT = "instant"
ONE_QUOTE = "one_quote"
THREE_QUOTES = "three_quotes"
NO_VENDOR = "no_vendor"
OFFBOARDING = "offboarding"

HISTORY_MIN = 3
HISTORY_WINDOW = 9
QUOTES_WANTED = 3
MAX_PHOTOS_TO_VENDOR = 3


class ApprovalRequired(PermissionError):
    """A work order above the building's limit was about to be sent without an approver."""


@dataclass
class Decision:
    route: str
    estimate_agorot: int | None = None
    basis: str = "unknown"                 # given | history | price_list | unknown | contract
    vendor_id: int | None = None
    vendor_ids: tuple[int, ...] = ()       # three_quotes: who is asked
    note: str = ""


# ----------------------------------------------------------------------------
# Vendors of a building
# ----------------------------------------------------------------------------
def _links(db: Session, building_id: int, trade: str) -> list[BuildingVendor]:
    return list(db.scalars(select(BuildingVendor).where(BuildingVendor.building_id == building_id,
                                                        BuildingVendor.trade == trade)
                           .order_by(BuildingVendor.is_default.desc(), BuildingVendor.id)))


def contract_link(db: Session, building_id: int, trade: str, today: date | None = None) -> BuildingVendor | None:
    """The service contract that covers this trade today, if any."""
    today = today or local_today()
    for link in _links(db, building_id, trade):
        if link.contract_monthly_agorot is None and not link.contract_file_path:
            continue
        if link.contract_end_date is not None and link.contract_end_date < today:
            continue
        return link
    return None


def assignment_basis(db: Session, ticket: Ticket) -> str | None:
    """How the current vendor got the ticket: contract | instant_limit | quote | emergency_limit | manual."""
    assigned = tickets.last_event(db, ticket.id, "assigned")
    return (assigned.data_json or {}).get("basis") if assigned else None


def is_contract_work(db: Session, ticket: Ticket) -> bool:
    """Work under a service contract: paid by the contract's monthly invoice, so the
    ticket closes without an invoice of its own."""
    return assignment_basis(db, ticket) == "contract"


def eligible_vendors(db: Session, building_id: int, trade: str, *, ticket: Ticket | None = None,
                     limit: int | None = None, exclude: set[int] | None = None, wider: bool = False) -> list[Vendor]:
    """Vendors who may be given work of this trade in this building: the building's own
    (default first), and with wider=True also other active vendors of the trade, best
    rated first. Ineligible ones are skipped and reported to the owner."""
    exclude = exclude or set()
    out: list[Vendor] = []
    seen: set[int] = set(exclude)
    ordered = [link.vendor for link in _links(db, building_id, trade)]
    if wider:
        ordered += list(db.scalars(select(Vendor).where(Vendor.trade == trade, Vendor.active.is_(True))
                                   .order_by(Vendor.rating.desc().nulls_last(), Vendor.id)))
    for vendor in ordered:
        if vendor is None or vendor.id in seen:
            continue
        seen.add(vendor.id)
        if not vendor_quality.is_eligible(vendor):
            vendor_quality.alert_ineligible(db, vendor, building_id, T.CATEGORY_HE.get(trade, trade), ticket)
            continue
        if not vendor.phone_e164:
            continue
        out.append(vendor)
        if limit and len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------
# Estimate
# ----------------------------------------------------------------------------
def _median(values: list[int]) -> int:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) // 2


def history_estimate(db: Session, ticket: Ticket) -> int | None:
    rows = db.execute(
        select(Expense.amount_agorot).join(Ticket, Ticket.id == Expense.ticket_id)
        .where(Expense.building_id == ticket.building_id, Ticket.category == ticket.category,
               Ticket.status == TicketStatus.CLOSED, Ticket.id != ticket.id)
        .order_by(Ticket.closed_at.desc()).limit(HISTORY_WINDOW)).all()
    amounts = [row[0] for row in rows]
    return _median(amounts) if len(amounts) >= HISTORY_MIN else None


def _prices(vendor: Vendor | None) -> dict:
    return vendor.price_list_json if vendor is not None and isinstance(vendor.price_list_json, dict) else {}


def price_list_item_estimate(vendor: Vendor | None, description: str) -> int | None:
    """price_list_json: {"visit": agorot, "hour": agorot, "items": {"<Hebrew name>": agorot}}.
    An item whose name appears in the description: its price plus the visit fee."""
    prices = _prices(vendor)
    visit = prices.get("visit") if isinstance(prices.get("visit"), int) else 0
    items = prices.get("items") if isinstance(prices.get("items"), dict) else {}
    text = " ".join((description or "").split())
    matched = [price for name, price in items.items() if isinstance(price, int) and name and name in text]
    return max(matched) + visit if matched else None


def price_list_basic_estimate(vendor: Vendor | None) -> int | None:
    """No item matched: the visit fee plus one hour of work, when the vendor gave them."""
    prices = _prices(vendor)
    visit = prices.get("visit") if isinstance(prices.get("visit"), int) else 0
    hour = prices.get("hour") if isinstance(prices.get("hour"), int) else 0
    return (visit + hour) or None


def estimate(db: Session, ticket: Ticket, vendor: Vendor | None, given_agorot: int | None = None) -> tuple[int | None, str]:
    """(agorot, basis). Most specific first: a given amount; a price-list item named in the
    description; the building's own history for the category; the vendor's basic visit price."""
    if given_agorot is not None:
        return given_agorot, "given"
    if ticket.estimated_agorot is not None:
        return ticket.estimated_agorot, "given"
    from_item = price_list_item_estimate(vendor, ticket.description or "")
    if from_item is not None:
        return from_item, "price_list"
    from_history = history_estimate(db, ticket)
    if from_history is not None:
        return from_history, "history"
    basic = price_list_basic_estimate(vendor)
    if basic is not None:
        return basic, "price_list"
    return None, "unknown"


# ----------------------------------------------------------------------------
# Decision
# ----------------------------------------------------------------------------
def decide(db: Session, ticket: Ticket, estimate_agorot: int | None = None) -> Decision:
    """Choose the route. Reads only; sends nothing."""
    building = db.get(Building, ticket.building_id)
    trade = ticket.category
    if trade == "other":
        return Decision(NO_VENDOR, note="category_other")
    link = contract_link(db, building.id, trade)
    if link is not None and link.vendor is not None:
        if vendor_quality.is_eligible(link.vendor) and link.vendor.phone_e164:
            return Decision(CONTRACT, 0, "contract", link.vendor_id)
        vendor_quality.alert_ineligible(db, link.vendor, building.id, T.CATEGORY_HE.get(trade, trade), ticket)
    vendors = eligible_vendors(db, building.id, trade, ticket=ticket)
    default = vendors[0] if vendors else None
    amount, basis = estimate(db, ticket, default, estimate_agorot)
    if amount is not None and amount <= building.instant_limit_agorot:
        if default is None:
            return Decision(NO_VENDOR, amount, basis)
        return Decision(INSTANT, amount, basis, default.id)
    if building.status == BuildingStatus.OFFBOARDING:
        return Decision(OFFBOARDING, amount, basis)
    if amount is not None and amount > building.quotes_limit_agorot:
        asked = eligible_vendors(db, building.id, trade, ticket=ticket, limit=QUOTES_WANTED, wider=True)
        if not asked:
            return Decision(NO_VENDOR, amount, basis)
        return Decision(THREE_QUOTES, amount, basis, asked[0].id, tuple(v.id for v in asked))
    if default is None:
        return Decision(NO_VENDOR, amount, basis)
    return Decision(ONE_QUOTE, amount, basis, default.id, (default.id,))


def triage(db: Session, ticket: Ticket, estimate_agorot: int | None = None) -> Decision:
    """Decide and act: new -> triaged, then the first step of the chosen route."""
    from app.dispatch import quotes

    if ticket.status == TicketStatus.NEW:
        tickets.transition(db, ticket, TicketStatus.TRIAGED)
    decision = decide(db, ticket, estimate_agorot)
    building = db.get(Building, ticket.building_id)
    if decision.estimate_agorot is not None and decision.route != CONTRACT:
        ticket.estimated_agorot = decision.estimate_agorot
    tickets.add_event(db, ticket, "triage", {
        "route": decision.route, "estimate_agorot": decision.estimate_agorot, "basis": decision.basis,
        "vendor_id": decision.vendor_id, "vendor_ids": list(decision.vendor_ids), "note": decision.note,
        "instant_limit_agorot": building.instant_limit_agorot, "quotes_limit_agorot": building.quotes_limit_agorot})
    if decision.route == CONTRACT:
        assign(db, ticket, db.get(Vendor, decision.vendor_id), approved_agorot=0, basis="contract")
    elif decision.route == INSTANT:
        assign(db, ticket, db.get(Vendor, decision.vendor_id), approved_agorot=building.instant_limit_agorot,
               basis="instant_limit")
    elif decision.route in (ONE_QUOTE, THREE_QUOTES):
        asked = [db.get(Vendor, vendor_id) for vendor_id in decision.vendor_ids]
        quotes.request_quotes(db, ticket, asked, wanted=QUOTES_WANTED if decision.route == THREE_QUOTES else 1)
    else:
        if tickets.escalate(db, ticket, decision.route):
            notify.to_owner(db, "ticket_needs_owner",
                            T.owner_no_vendor(ticket.id, building.address, T.CATEGORY_HE.get(ticket.category, ticket.category),
                                              tickets.summary(ticket), offboarding=decision.route == OFFBOARDING),
                            building_id=building.id, detail={"ticket_id": ticket.id, "reason": decision.route})
    return decision


# ----------------------------------------------------------------------------
# Assignment and the work order
# ----------------------------------------------------------------------------
def spending_limit(building: Building, ticket: Ticket) -> int:
    """What may be ordered for this ticket with no committee member's approval."""
    return building.emergency_limit_agorot if tickets.is_emergency(ticket) else building.instant_limit_agorot


def needs_approver(db: Session, ticket: Ticket, amount_agorot: int | None = None) -> bool:
    building = db.get(Building, ticket.building_id)
    amount = ticket.approved_agorot if amount_agorot is None else amount_agorot
    return (amount or 0) > spending_limit(building, ticket)


def contact_person(db: Session, ticket: Ticket) -> Person | None:
    """Who the vendor coordinates with: the reporter, else a committee member."""
    people = tickets.reporters(db, ticket) or notify.committee_people(db, ticket.building_id)
    return people[0] if people else None


def assign(db: Session, ticket: Ticket, vendor: Vendor, *, approved_agorot: int, basis: str,
           approved_by_person_id: int | None = None, actor: str = "system") -> Ticket:
    """Give the ticket to a vendor and send the work order. `approved_agorot` is the most
    the vendor may charge; above the limit the approver's id is required."""
    reason = vendor_quality.ineligible_reason(vendor)
    if reason is not None:
        vendor_quality.alert_ineligible(db, vendor, ticket.building_id, T.CATEGORY_HE.get(ticket.category, ticket.category), ticket)
        raise ValueError(f"vendor {vendor.id} cannot be assigned: {reason}")
    if needs_approver(db, ticket, approved_agorot) and approved_by_person_id is None and ticket.approved_by_person_id is None:
        raise ApprovalRequired(f"ticket {ticket.id}: {approved_agorot} agorot is above the limit and nobody approved it")
    ticket.assigned_vendor_id = vendor.id
    ticket.approved_agorot = approved_agorot
    if approved_by_person_id is not None:
        ticket.approved_by_person_id = approved_by_person_id
    ticket.scheduled_for = None
    tickets.transition(db, ticket, TicketStatus.ASSIGNED, actor=actor,
                       data={"vendor_id": vendor.id, "approved_agorot": approved_agorot, "basis": basis,
                             "approved_by_person_id": ticket.approved_by_person_id})
    audit.record(db, action="ticket_assigned", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                 actor_name=actor, after={"vendor_id": vendor.id, "approved_agorot": approved_agorot, "basis": basis,
                                          "approved_by_person_id": ticket.approved_by_person_id})
    send_work_order(db, ticket)
    return ticket


def send_work_order(db: Session, ticket: Ticket, *, again: bool = False) -> None:
    """The work order to the assigned vendor (plan 4.4 step 6): address, contact, what to
    do, photos, the approved price. Refuses when the amount is above the limit and no
    committee member approved it."""
    if ticket.assigned_vendor_id is None:
        raise ValueError(f"ticket {ticket.id} has no vendor")
    if needs_approver(db, ticket) and ticket.approved_by_person_id is None:
        audit.record(db, action="work_order_refused", entity="tickets", entity_id=ticket.id, building_id=ticket.building_id,
                     after={"approved_agorot": ticket.approved_agorot, "reason": "no_approver"})
        raise ApprovalRequired(f"ticket {ticket.id}: work order above the limit without approved_by_person_id")
    vendor = db.get(Vendor, ticket.assigned_vendor_id)
    building = db.get(Building, ticket.building_id)
    contact = contact_person(db, ticket)
    contract = (ticket.approved_agorot or 0) == 0
    pictures = tickets.photos(db, ticket)[:MAX_PHOTOS_TO_VENDOR]
    price_text = T.price_terms(ticket.approved_agorot, contract=contract, capped=_is_cap(db, ticket),
                               emergency=tickets.is_emergency(ticket))
    text = T.work_order(vendor.name, ticket.id, building.address, building.city, tickets.summary(ticket, 300),
                        contact.full_name if contact else None, format_phone_local(contact.phone_e164) if contact else None,
                        price_text, len(pictures), again=again)
    notify.to_vendor(db, vendor, notify.T_WORK_ORDER, text,
                     {"vendor_name": vendor.name, "ticket_id": ticket.id, "building_address": f"{building.address}, {building.city}",
                      "work_text": tickets.summary(ticket, 300), "contact_text": T.contact_text(contact),
                      "price_text": price_text},
                     building_id=building.id, ticket=ticket, about="work_order", emergency=tickets.is_emergency(ticket))
    for path in pictures:
        notify.document_to_vendor(db, vendor, path, T.photo_caption(ticket.id), building_id=building.id,
                                  emergency=tickets.is_emergency(ticket))
    tickets.add_event(db, ticket, "work_order_sent", {"vendor_id": vendor.id, "approved_agorot": ticket.approved_agorot,
                                                      "approved_by_person_id": ticket.approved_by_person_id,
                                                      "photos": len(pictures), "again": again})


def _is_cap(db: Session, ticket: Ticket) -> bool:
    """True when approved_agorot is a ceiling (instant or emergency limit), not a quoted price."""
    return assignment_basis(db, ticket) in ("instant_limit", "emergency_limit", "manual")


def assign_manually(db: Session, ticket_id: int, vendor_id: int, by_person_id: int, *,
                    approved_agorot: int | None = None) -> Ticket:
    """The owner or a committee member picks the vendor (dashboard). The amount defaults
    to the limit that needs no approval; above it, `by_person_id` must be a committee
    member of the building who may approve (app.dispatch.approvals checks it)."""
    from app.dispatch import approvals

    ticket = tickets.get(db, ticket_id)
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise LookupError(f"vendor {vendor_id} not found")
    building = db.get(Building, ticket.building_id)
    amount = spending_limit(building, ticket) if approved_agorot is None else approved_agorot
    approver = None
    if needs_approver(db, ticket, amount):
        approvals.check_approver(db, ticket, by_person_id, vendor_id=vendor.id)
        approver = by_person_id
    return assign(db, ticket, vendor, approved_agorot=amount, basis="manual", approved_by_person_id=approver,
                  actor=f"person:{by_person_id}")
