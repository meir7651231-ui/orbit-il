"""Fixtures of the agent tests: one small building with every kind of sender, a second
building (for isolation), and `Chat`, which sends a WhatsApp message exactly as the
webhook would and returns what was sent back."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.adapters import factory
from app.billing import payments
from app.core import models as m
from app.core import timeutil, webhooks

MONDAY_NOON = datetime(2026, 12, 7, 12, 0, tzinfo=timeutil.local_tz())
FEE = 35_000

PHONES = {
    "chair": "+972501110001",        # דנה לוי: owner of unit 1, committee chair (can approve)
    "owner2": "+972501110002",       # יוסי כהן: owner of unit 2, one open charge for the current month
    "landlord3": "+972501110003",    # מיכל אברהם: owner of unit 3 (rented out)
    "tenant3": "+972501110013",      # עדי שחר: tenant of unit 3, the payer
    "debtor": "+972501110004",       # אבי מזרחי: owner of unit 4, two overdue months
    "treasurer": "+972501110005",    # רונית פרץ: owner of unit 5, treasurer (can approve)
    "two_units": "+972501110006",    # משה ביטון: owner of units 6 and 7
    "member_only": "+972501110008",  # committee member who does not live in the building, cannot approve
    "admin": "+972501110099",        # the company owner
    "plumber": "+972501110050",      # vendor
    "other_building": "+972501110070",   # resident of the second building
    "unknown": "+972559990000",
}
NAMES = {"chair": "דנה לוי", "owner2": "יוסי כהן", "landlord3": "מיכל אברהם", "tenant3": "עדי שחר", "debtor": "אבי מזרחי",
         "treasurer": "רונית פרץ", "two_units": "משה ביטון", "member_only": "נועה אזולאי", "admin": "בעל החברה",
         "other_building": "איתן גולן"}


@dataclass
class World:
    building: m.Building
    other: m.Building
    people: dict[str, m.Person] = field(default_factory=dict)
    units: dict[str, m.Unit] = field(default_factory=dict)
    vendors: dict[str, m.Vendor] = field(default_factory=dict)


def build_world(db) -> World:
    building = m.Building(
        name="הדקל 12", address="הדקל 12", city="רעננה", gush="6580", helka="214", units_count=7, has_elevator=True,
        status=m.BuildingStatus.ACTIVE, bank_name="הבנק הבינלאומי", bank_branch="045", bank_account="000123456",
        main_water_valve_note="הברז הראשי נמצא בארון המים בקומת הכניסה, מימין לדלת חדר האשפה.",
        emergency_numbers_json={"elevator_rescue": "03-5550101", "gas_company": "03-5550102", "fire": "102",
                                "ambulance": "101", "police": "100"}, start_date=date(2026, 9, 1))
    other = m.Building(name="הרימון 8", address="הרימון 8", city="כפר סבא", units_count=1, status=m.BuildingStatus.ACTIVE,
                       bank_name="בנק אחר", bank_branch="777", bank_account="999888777",
                       emergency_numbers_json={"elevator_rescue": "09-7770001"})
    db.add_all([building, other])
    db.flush()
    world = World(building=building, other=other)
    for key, name in NAMES.items():
        person = m.Person(full_name=name, phone_e164=PHONES[key], verified=True)
        db.add(person)
        world.people[key] = person
    db.flush()
    for number in range(1, 8):
        unit = m.Unit(building_id=building.id, number=str(number), floor=(number + 1) // 2, area_sqm=80.0,
                      monthly_fee_agorot=FEE)
        db.add(unit)
        world.units[str(number)] = unit
    other_unit = m.Unit(building_id=other.id, number="1", floor=1, area_sqm=75.0, monthly_fee_agorot=FEE)
    db.add(other_unit)
    db.flush()
    world.units["other:1"] = other_unit

    def link(unit_key: str, person_key: str, role: str, payer: bool) -> None:
        db.add(m.UnitPerson(unit_id=world.units[unit_key].id, person_id=world.people[person_key].id, role=role,
                            is_payer=payer, from_date=date(2026, 9, 1)))

    link("1", "chair", "owner", True)
    link("2", "owner2", "owner", True)
    link("3", "landlord3", "owner", False)
    link("3", "tenant3", "tenant", True)
    link("4", "debtor", "owner", True)
    link("5", "treasurer", "owner", True)
    link("6", "two_units", "owner", True)
    link("7", "two_units", "owner", True)
    link("other:1", "other_building", "owner", True)
    db.add_all([
        m.CommitteeMember(building_id=building.id, person_id=world.people["chair"].id, role=m.CommitteeRole.CHAIR,
                          can_approve=True, is_bank_signatory=True),
        m.CommitteeMember(building_id=building.id, person_id=world.people["treasurer"].id, role=m.CommitteeRole.TREASURER,
                          can_approve=True, is_bank_signatory=True),
        m.CommitteeMember(building_id=building.id, person_id=world.people["member_only"].id, role=m.CommitteeRole.MEMBER,
                          can_approve=False),
        m.User(person_id=world.people["admin"].id, role=m.UserRole.ADMIN),
    ])
    for trade, name, phone in (("plumbing", "אינסטלציה מהירה", PHONES["plumber"]), ("gardening", "גן ירוק גינון", "+972501110051"),
                               ("elevator", "מעליות הצפון", "+972501110052")):
        vendor = m.Vendor(name=name, trade=trade, phone_e164=phone, active=True)
        db.add(vendor)
        db.flush()
        world.vendors[trade] = vendor
        db.add(m.BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=trade, is_default=True,
                                is_on_call=trade != "gardening"))
    db.add(m.RecurringTask(building_id=building.id, title="גינון", trade=m.Trade.GARDENING,
                           vendor_id=world.vendors["gardening"].id, rrule="FREQ=WEEKLY", next_due=date(2026, 12, 15)))

    def charge(unit_key: str, period: str, due: date) -> None:
        unit = world.units[unit_key]
        db.add(m.Charge(building_id=unit.building_id, unit_id=unit.id, period=period, type=m.ChargeType.MONTHLY,
                        amount_agorot=FEE, due_date=due, description=f"תשלום חודשי {period}"))

    charge("1", "2026-11", date(2026, 11, 10))
    charge("2", "2026-12", date(2026, 12, 10))
    charge("3", "2026-11", date(2026, 11, 10))
    charge("4", "2026-10", date(2026, 10, 10))
    charge("4", "2026-11", date(2026, 11, 10))
    charge("other:1", "2026-11", date(2026, 11, 10))
    db.flush()
    # unit 1 paid November by card (issues receipt number 1); the tenant of unit 3 paid too
    payments.record_payment(db, building_id=building.id, unit_id=world.units["1"].id, amount_agorot=FEE, method="card",
                            source="manual", send_receipt=False)
    payments.record_payment(db, building_id=building.id, unit_id=world.units["3"].id, amount_agorot=FEE, method="bit",
                            source="manual", payer_person_id=world.people["tenant3"].id, send_receipt=False)
    db.commit()
    return world


@pytest.fixture
def world(db) -> World:
    timeutil.set_clock(lambda: MONDAY_NOON)
    return build_world(db)


class Chat:
    """Send messages as a phone number through the real inbound path."""

    def __init__(self, db) -> None:
        self.db = db

    def say(self, phone: str, text: str = "", media_path: str | None = None) -> list[str]:
        """Returns the texts sent back to this phone (in order)."""
        return [body for to, body in self.say_all(phone, text, media_path) if to == phone]

    def say_all(self, phone: str, text: str = "", media_path: str | None = None) -> list[tuple[str, str]]:
        """Every message the system sent because of this one: (to_phone, text)."""
        db = self.db
        last_id = db.scalar(select(m.Outbox.id).order_by(m.Outbox.id.desc()).limit(1)) or 0
        webhooks.process_whatsapp_payload(db, {"messages": [{
            "from_phone": phone, "text": text, "media_path": media_path,
            "provider_message_id": f"test_{uuid.uuid4().hex}", "received_at": timeutil.utcnow().isoformat()}]})
        db.commit()
        out = []
        for row in db.scalars(select(m.Outbox).where(m.Outbox.id > last_id).order_by(m.Outbox.id)):
            payload = row.payload_json or {}
            out.append((row.to_phone, payload.get("body") or (payload.get("params") or {}).get("text")
                        or payload.get("caption") or ""))
        return out

    def conversation(self, phone: str) -> m.Conversation:
        self.db.expire_all()
        return self.db.scalars(select(m.Conversation).where(m.Conversation.phone_e164 == phone)).first()

    def last_out(self, phone: str) -> m.Message:
        conversation = self.conversation(phone)
        return self.db.scalars(select(m.Message).where(m.Message.conversation_id == conversation.id,
                                                       m.Message.direction == m.MessageDirection.OUT)
                               .order_by(m.Message.id.desc())).first()

    def tool_names(self, phone: str) -> list[str]:
        message = self.last_out(phone)
        return [c["name"] for c in (message.llm_tool_calls_json or [])] if message else []


@pytest.fixture
def chat(db, world) -> Chat:
    return Chat(db)


@pytest.fixture
def llm():
    return factory.get_llm()
