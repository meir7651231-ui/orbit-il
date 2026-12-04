"""Fixtures of the billing tests: a 24-unit building with real-looking names (the bank
sample files in tests/billing/samples/ were generated for exactly these people)."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app.billing import charges, common
from app.core import models as m
from app.core import timeutil
from tests.conftest import make_phone

OWNERS = [
    "דנה לוי", "יוסי כהן", "מיכל אברהם", "אבי מזרחי", "רונית פרץ", "משה ביטון", "שירה דהן", "אלון פרידמן",
    "נועה אזולאי", "איתן גולן", "תמר שפירא", "עומר חדד", "יעל רוזנברג", "רחל כהן", "הילה קפלן", "רון מלכה",
    "ליאת וקנין", "עידו ברק", "אורית סויסה", "ניר שלום", "קרן אלון", "דוד טל", "סיגל נחום", "גיא אוחיון",
]
TENANTS = {4: "עדי שחר", 9: "בר זיו"}          # unit number -> tenant who pays
VENDOR_NAMES = {"cleaning": "מבריק שירותי ניקיון", "gardening": "גן ירוק גינון", "elevator": "מעליות הצפון"}
FEE = 35_000


def local(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    """A local (Asia/Jerusalem) moment as an aware UTC datetime."""
    return timeutil.ensure_utc(datetime(year, month, day, hour, minute, tzinfo=timeutil.local_tz()))


def make_billing_building(db, *, units: int = 24, name: str = "הדקל 12", fee: int = FEE, areas: list[float] | None = None,
                          start: date | None = date(2026, 12, 1), **kwargs) -> m.Building:
    building = m.Building(name=name, address=name, city="רעננה", gush="6580", helka="214", units_count=units,
                          status=m.BuildingStatus.ACTIVE, bank_name="הבנק הבינלאומי", bank_branch="045",
                          bank_account="000123456", start_date=start, **kwargs)
    db.add(building)
    db.flush()
    committee = []
    for number in range(1, units + 1):
        area = areas[number - 1] if areas else float(70 + (number % 5) * 8)
        unit = m.Unit(building_id=building.id, number=str(number), floor=(number - 1) // 4 + 1, area_sqm=area,
                      monthly_fee_agorot=fee)
        db.add(unit)
        owner = m.Person(full_name=OWNERS[number - 1] if number <= len(OWNERS) else f"בעלים {number}",
                         phone_e164=make_phone(), verified=True)
        db.add(owner)
        db.flush()
        tenant_name = TENANTS.get(number)
        db.add(m.UnitPerson(unit_id=unit.id, person_id=owner.id, role=m.UnitRole.OWNER, is_payer=tenant_name is None))
        if tenant_name:
            tenant = m.Person(full_name=tenant_name, phone_e164=make_phone(), verified=True)
            db.add(tenant)
            db.flush()
            db.add(m.UnitPerson(unit_id=unit.id, person_id=tenant.id, role=m.UnitRole.TENANT, is_payer=True))
        if number in (1, 5):
            committee.append(owner)
    for index, person in enumerate(committee):
        db.add(m.CommitteeMember(building_id=building.id, person_id=person.id,
                                 role=m.CommitteeRole.CHAIR if index == 0 else m.CommitteeRole.TREASURER,
                                 can_approve=True, is_bank_signatory=True))
    db.flush()
    return building


def units_of(db, building: m.Building) -> list[m.Unit]:
    return charges.building_units(db, building.id)


def unit_by_number(db, building: m.Building, number: int | str) -> m.Unit:
    return next(u for u in units_of(db, building) if u.number == str(number))


def chair_of(db, building: m.Building) -> m.Person:
    return common.committee_people(db, building.id, approvers=True)[0]


def make_vendors(db) -> dict[str, m.Vendor]:
    vendors = {trade: m.Vendor(name=name, trade=trade, phone_e164=make_phone()) for trade, name in VENDOR_NAMES.items()}
    db.add_all(vendors.values())
    db.flush()
    return vendors


def outbox_texts(db, phone: str | None = None) -> list[str]:
    """Text of every queued/sent template or text message (optionally to one phone)."""
    rows = db.query(m.Outbox).order_by(m.Outbox.id).all()
    out = []
    for row in rows:
        if phone is not None and row.to_phone != phone:
            continue
        payload = row.payload_json or {}
        text = payload.get("body") or (payload.get("params") or {}).get("text") or payload.get("caption")
        if text:
            out.append(text)
    return out


@pytest.fixture
def bld(db) -> m.Building:
    building = make_billing_building(db)
    db.commit()
    return building
