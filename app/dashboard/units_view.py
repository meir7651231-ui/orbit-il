"""What the units screens draw (the lobby wall of mailboxes, the floor corridor, the year strip
and the intercom), computed from records the database already holds. No business rules here:
balances, overdue debt and paid amounts come from the billing package as they are.

A unit's place ON its floor is not recorded anywhere, so nothing here invents one: units of a
floor are listed in the order of their numbers.
"""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, debt, payments
from app.core.auth import CurrentUser
from app.core.models import (
    Building,
    Charge,
    ChargeStatus,
    ChargeType,
    Conversation,
    HandoffStatus,
    Payment,
    PaymentAllocation,
    Person,
    Unit,
    UnitPerson,
)
from app.core.timeutil import local_today
from app.dashboard.masterdata import unit_sort_key

MONTHS_SHORT_HE = ["ינו", "פבר", "מרץ", "אפר", "מאי", "יונ", "יול", "אוג", "ספט", "אוק", "נוב", "דצמ"]
STATE_HE = {"ok": "מאוזנת", "due": "יש יתרה לתשלום, עוד לא בפיגור", "debt": "בחוב שבפיגור"}
YEAR_STATE_HE = {"paid": "שולם", "part": "שולם חלקית", "debt": "לא שולם", "wait": "טרם הגיע מועד התשלום",
                 "open": "חיוב ריבית פתוח, לא נספר כחוב בפיגור", "none": "אין חיוב"}
WALL_COLUMNS_MAX = 8      # mailboxes in one row of the wall; a floor with more units wraps to another row


def state_of(balance: int, overdue: int) -> str:
    """The lamp of a unit: "debt" when part of what it owes is past its due date, "due" when it
    owes only charges that are not due yet, "ok" otherwise (balanced or in credit)."""
    if overdue > 0:
        return "debt"
    return "due" if balance > 0 else "ok"


def primary_name(people: list[dict]) -> str:
    """The name on the mailbox: who pays, else the first owner, else whoever is registered."""
    for pick in (lambda p: p["is_payer"], lambda p: p["role"] == "owner", lambda p: True):
        for person in people:
            if pick(person):
                return person["name"]
    return ""


def by_floor(rows: list[dict]) -> list[dict]:
    """Rows of units grouped by their real floor, top floor first (as on a wall of mailboxes);
    units with no floor on record come last, in a group of their own."""
    floors: dict[int | None, list[dict]] = {}
    for row in rows:
        floors.setdefault(row["unit"].floor, []).append(row)
    ordered = sorted((f for f in floors if f is not None), reverse=True) + ([None] if None in floors else [])
    return [{"floor": floor, "units": sorted(floors[floor], key=lambda r: unit_sort_key(r["unit"].number))}
            for floor in ordered]


def lobby(rows: list[dict]) -> dict:
    """The wall: floors with their units, how many columns it needs, and the three counters."""
    for row in rows:
        row["state"] = state_of(row["balance"], row["overdue"])
        row["name"] = primary_name(row["owners"] + row["tenants"])
    floors = by_floor(rows)
    widest = max((len(f["units"]) for f in floors), default=1)
    columns = max(1, min(widest, WALL_COLUMNS_MAX))
    narrow = columns if columns <= 4 else (3 if columns <= 6 else 4)      # the same wall on a phone
    for f in floors:        # blank plates that close a row which has fewer boxes than the wall is wide
        f["blanks"] = -len(f["units"]) % columns
        f["blanks_narrow"] = -len(f["units"]) % narrow
    in_use = [r for r in rows if r["unit"].active]
    return {"floors": floors, "columns": columns,
            "counts": {state: sum(1 for r in in_use if r["state"] == state) for state in STATE_HE}}


def waiting_messages(db: Session, building_id: int, user: CurrentUser) -> list[dict]:
    """Residents of the building whose conversation waits for a person and nobody took it yet
    (conversations.handoff_status = pending), oldest first, each with the unit it belongs to.

    Only the company owner sees them. Every handoff lands in the owner's queue (/admin/handoff), and
    that queue is the only place the system has ever shown what a resident wrote to the assistant.
    A committee member gets nothing here, also for a request the resident was told goes to the
    committee: the owner brings those to them (app/agent/texts.py, handoff_ack), and such a request
    may be a complaint about a neighbour who sits on the committee. Empty when there are none."""
    if not user.is_admin:
        return []
    today = local_today()
    out = []
    for conversation in db.scalars(select(Conversation).where(Conversation.building_id == building_id,
                                                              Conversation.handoff_status == HandoffStatus.PENDING,
                                                              Conversation.person_id.is_not(None))
                                   .order_by(Conversation.id)):
        record = (conversation.state_json or {}).get("handoff") or {}
        link = db.execute(select(UnitPerson, Unit).join(Unit, Unit.id == UnitPerson.unit_id)
                          .where(UnitPerson.person_id == conversation.person_id, Unit.building_id == building_id)
                          .order_by(UnitPerson.id)).all()
        link = [(up, unit) for up, unit in link if up.to_date is None or up.to_date >= today]
        if not link:
            continue
        unit_person, unit = link[0]
        out.append({"conversation_id": conversation.id, "unit_id": unit.id, "unit_number": unit.number,
                    "name": unit_person.person.full_name, "topic": record.get("topic") or "other",
                    "summary": (record.get("summary") or "").strip(), "opened_at": record.get("opened_at"),
                    "can_open": True})
    out.sort(key=lambda row: row["opened_at"] or "")
    return out


def building_lamps(db: Session, building_id: int, today: date) -> dict[int, dict]:
    """unit id -> {"unit", "balance", "overdue", "people"} for every unit of a building, read with a
    handful of statements whatever the number of units. The figures are the ones the billing
    package gives one unit at a time (payments.unit_balance, debt.overdue_total and the people rows
    of the units screen); tests hold the two to the same answer."""
    units = list(db.scalars(select(Unit).where(Unit.building_id == building_id).order_by(Unit.id)))
    out = {unit.id: {"unit": unit, "balance": 0, "overdue": 0, "people": []} for unit in units}
    if not out:
        return out
    building = db.get(Building, building_id)
    of_building = select(Unit.id).where(Unit.building_id == building_id)       # by unit, as the billing package reads them
    has_basis = bool((building.late_interest_basis or "").strip())
    charged = db.execute(select(Charge.unit_id, func.sum(Charge.amount_agorot))
                         .where(Charge.unit_id.in_(of_building), Charge.status != ChargeStatus.CANCELLED)
                         .group_by(Charge.unit_id)).all()
    paid = db.execute(select(Payment.unit_id, func.sum(Payment.amount_agorot))
                      .where(Payment.unit_id.in_(of_building)).group_by(Payment.unit_id)).all()
    for unit_id, amount in charged:
        if unit_id in out:
            out[unit_id]["balance"] += amount or 0
    for unit_id, amount in paid:
        if unit_id in out:
            out[unit_id]["balance"] -= amount or 0
    live = list(db.scalars(select(Charge).where(Charge.unit_id.in_(of_building), Charge.status.in_(payments.LIVE))))
    allocated = dict(db.execute(
        select(PaymentAllocation.charge_id, func.sum(PaymentAllocation.amount_agorot))
        .join(Charge, Charge.id == PaymentAllocation.charge_id)
        .where(Charge.unit_id.in_(of_building), Charge.status.in_(payments.LIVE))
        .group_by(PaymentAllocation.charge_id)).all())
    for charge in live:
        if charge.unit_id not in out or (charge.type == ChargeType.INTEREST and not has_basis):
            continue
        if (charge.due_date or debt.anchor_date(charge)) > today:
            continue
        rest = charge.amount_agorot - (allocated.get(charge.id) or 0)
        if rest > 0:
            out[charge.unit_id]["overdue"] += rest
    links = db.execute(select(UnitPerson, Person).join(Person, Person.id == UnitPerson.person_id)
                       .where(UnitPerson.unit_id.in_(of_building)).order_by(UnitPerson.unit_id, UnitPerson.id)).all()
    for link, person in links:
        if link.to_date is not None and link.to_date < today:
            continue
        out[link.unit_id]["people"].append({"name": person.full_name, "phone": person.phone_e164, "role": link.role.value,
                                            "is_payer": link.is_payer, "person_id": link.person_id})
    return out


def floor_view(db: Session, building_id: int, unit: Unit, today: date, people_of=None) -> dict:
    """The corridor of the unit's floor and the section of the whole building: every real floor
    with the units on it, their names and lamps (building_lamps: a few statements for the whole
    building, not several per unit). `people_of(unit_id)`, when given, replaces the people rows."""
    rows = []
    for figures in building_lamps(db, building_id, today).values():
        other = figures["unit"]
        if not other.active and other.id != unit.id:
            continue
        people = people_of(other.id) if people_of is not None else figures["people"]
        rows.append({"unit": other, "balance": figures["balance"], "state": state_of(figures["balance"], figures["overdue"]),
                     "name": primary_name(people), "current": other.id == unit.id})
    floors = by_floor(rows)
    index = next(i for i, f in enumerate(floors) if f["floor"] == unit.floor)
    numbered = [f for f in floors if f["floor"] is not None]
    above = below = None
    if unit.floor is not None:
        higher = [f for f in numbered if f["floor"] > unit.floor]
        lower = [f for f in numbered if f["floor"] < unit.floor]
        above = higher[-1] if higher else None          # floors are listed top first
        below = lower[0] if lower else None
    return {"floors": floors, "here": floors[index], "above": above, "below": below, "total": len(rows)}


def year_strip(db: Session, unit_id: int, today: date) -> list[dict]:
    """The current year month by month: what was charged for the month, what was paid against
    those charges, how much of the rest is overdue, and one state per month (see YEAR_STATE_HE).

    Charged and paid follow the ledger (ledger.unit_statement): every charge that was not cancelled
    counts, interest charges too. What is LATE follows debt.overdue_items and nothing else, so the
    red months of the strip always add up to the overdue debt the lamp and the balance line show
    (debt.overdue_total, as far as it belongs to this year). An interest charge of a building with
    no recorded basis for interest is in the ledger but is not overdue debt: its month is "open"
    (amber), never red."""
    months = [{"month": i + 1, "label": MONTHS_SHORT_HE[i], "charged": 0, "paid": 0, "overdue": 0, "passed": False}
              for i in range(12)]
    overdue = {item.charge.id: item.balance_agorot for item in debt.overdue_items(db, unit_id, today)}
    for charge in db.scalars(select(Charge).where(Charge.unit_id == unit_id, Charge.status != ChargeStatus.CANCELLED,
                                                  Charge.period.like(f"{today.year}-%"))):
        if not common.PERIOD_RE.match(charge.period or ""):
            continue
        cell = months[int(charge.period[5:7]) - 1]
        paid = min(payments.charge_paid(db, charge.id), charge.amount_agorot)
        cell["charged"] += charge.amount_agorot
        cell["paid"] += paid
        cell["overdue"] += overdue.get(charge.id, 0)
        if paid < charge.amount_agorot and (charge.due_date or debt.anchor_date(charge)) <= today:
            cell["passed"] = True
    for cell in months:
        cell["late"] = cell["overdue"] > 0
        if cell["charged"] <= 0:
            cell["state"] = "none"
        elif cell["paid"] >= cell["charged"]:
            cell["state"] = "paid"
        elif cell["late"]:
            cell["state"] = "part" if cell["paid"] > 0 else "debt"
        else:               # owed but not overdue debt: not due yet, or interest with no recorded basis
            cell["state"] = "open" if cell.pop("passed") else "wait"
        cell.pop("passed", None)
        cell["state_he"] = YEAR_STATE_HE[cell["state"]]
    return months


def plate(address: str | None) -> dict:
    """The house-number plate: the street and the number, taken apart from the address on record
    ("הדקל 12" -> street "הדקל", number "12"). An address that does not end in a number gives none."""
    text = (address or "").strip()
    match = re.match(r"^(.*\S)\s+(\d+[^\s,]{0,2})$", text)
    return {"street": match.group(1), "number": match.group(2)} if match else {"street": text, "number": ""}
