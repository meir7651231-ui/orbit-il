"""Messages of feature 2 (package 10). All proactive: they wait for the sending window
(08:00-21:00, not on Shabbat or a holiday). None is sent as an emergency: a weather warning
is a forecast, and plan 4.5's closed list of emergencies (water in the building, a person
stuck in the lift...) is about something that IS happening in the building, which a feed
cannot know. Residents get a message only when the committee switched that on."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import messaging
from app.core.config import get_settings
from app.core.models import Building, Outbox, Person, Unit, UnitPerson, Vendor
from app.core.timeutil import local_today
from app.intake import notify as base

T_VENDOR_INSPECTION = "vendor_inspection_reminder"
T_RESIDENT_NOTICE = "building_maintenance_notice"

to_committee = base.to_committee
to_owner = base.to_owner


def to_vendor(db: Session, vendor: Vendor | None, building: Building, text: str) -> Outbox | None:
    if vendor is None or not vendor.phone_e164 or not vendor.active:
        return None
    full = f"שלום {vendor.name},\nלגבי הבניין ב{building.address}, {building.city}: {text}\nתודה,\n{base.signature()}"
    return messaging.send_template(
        db, vendor.phone_e164, T_VENDOR_INSPECTION,
        {"vendor_name": vendor.name, "building_address": f"{building.address}, {building.city}", "reminder_text": text[:700],
         "brand_name": get_settings().BRAND_NAME, "text": full},
        building_id=building.id, essential=True)


def to_residents(db: Session, building: Building, title: str, text: str) -> int:
    """Every current resident, once each. NOT essential: a resident who wrote "הסר" does not get it."""
    today = local_today()
    people = db.scalars(select(Person).join(UnitPerson, UnitPerson.person_id == Person.id).join(Unit, Unit.id == UnitPerson.unit_id)
                        .where(Unit.building_id == building.id, (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))
                        .order_by(Person.id)).unique().all()
    sent, seen = 0, set()
    for person in people:
        if not person.phone_e164 or person.phone_e164 in seen:
            continue
        seen.add(person.phone_e164)
        full = (f"שלום,\nהודעה לדיירי הבניין ב{building.address}: {title}.\n{text}\nתודה על ההבנה. לשאלות אפשר להשיב כאן.\n"
                f"{base.signature()}")
        messaging.send_template(db, person.phone_e164, T_RESIDENT_NOTICE,
                                {"building_address": building.address, "notice_title": title, "notice_text": text,
                                 "brand_name": get_settings().BRAND_NAME, "text": full},
                                building_id=building.id, essential=False)
        sent += 1
    return sent
