"""Fixtures of the dispatch tests: the small building of the agent tests ("הדקל 12", seven
units, a chair and a treasurer who may approve, the company owner), with the vendors a
dispatch needs: three plumbers (two on call), an electrician on call, a locksmith on call,
a gardener under a service contract, an elevator company on call.

`Flow` drives the real paths: residents and vendors write through the WhatsApp webhook
processing (so the router, the resident agent and the vendor agent all run), time moves
with a simulated clock, and the scheduled jobs are called as the scheduler would call them.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.adapters import factory
from app.core import messaging, timeutil
from app.core import models as m
from app.dispatch import emergency
from tests.agent.conftest import MONDAY_NOON, PHONES, Chat, World, build_world

VENDOR_PHONES = {
    "plumber": PHONES["plumber"],          # אינסטלציה מהירה: default plumber, on call first
    "plumber2": "+972501110060",           # שרברב השרון: linked to the building, on call second
    "plumber3": "+972501110061",           # צנרת פלוס: not linked to the building (asked only for three quotes)
    "electrician": "+972501110062",        # אור חשמל: default electrician, the only one on call
    "locksmith": "+972501110063",          # המנעולן של השכונה
    "gardener": "+972501110051",           # גן ירוק גינון: service contract
    "elevator": "+972501110052",           # מעליות הצפון
}
PLUMBER_PRICES = {"visit": 15_000, "hour": 15_000,
                  "items": {"החלפת ברז": 15_000, "החלפת צינור": 105_000, "החלפת קו ראשי": 485_000}}


def build_dispatch_world(db) -> World:
    world = build_world(db)
    building = world.building
    plumber = world.vendors["plumbing"]
    plumber.price_list_json, plumber.rating, plumber.night_callout_agorot = PLUMBER_PRICES, 4.0, 40_000
    plumber.available_shabbat_holidays = True
    world.vendors["plumber"] = plumber
    world.vendors["gardener"] = world.vendors["gardening"]

    def vendor(key: str, name: str, trade: str, *, linked: bool = True, default: bool = False, on_call: int | None = None,
               rating: float | None = 4.0, shabbat: bool = True) -> m.Vendor:
        row = m.Vendor(name=name, trade=trade, phone_e164=VENDOR_PHONES[key], active=True, rating=rating,
                       available_shabbat_holidays=shabbat)
        db.add(row)
        db.flush()
        world.vendors[key] = row
        if linked:
            db.add(m.BuildingVendor(building_id=building.id, vendor_id=row.id, trade=trade, is_default=default,
                                    is_on_call=on_call is not None, on_call_priority=on_call))
        return row

    vendor("plumber2", "שרברב השרון", "plumbing", on_call=2)
    vendor("plumber3", "צנרת פלוס", "plumbing", linked=False, rating=3.5)
    vendor("electrician", "אור חשמל", "electric", default=True, on_call=1)
    vendor("locksmith", "המנעולן של השכונה", "locksmith", default=True, on_call=1, shabbat=False)
    for link in db.scalars(select(m.BuildingVendor).where(m.BuildingVendor.building_id == building.id)):
        if link.vendor_id == plumber.id:
            link.on_call_priority = 1
        if link.vendor_id == world.vendors["gardening"].id:
            link.contract_monthly_agorot = 60_000
        if link.vendor_id == world.vendors["elevator"].id:
            link.on_call_priority = 1
    db.commit()
    return world


@pytest.fixture
def world(db) -> World:
    timeutil.set_clock(lambda: MONDAY_NOON)
    return build_dispatch_world(db)


class Flow:
    """Clock, chat and jobs for one test."""

    def __init__(self, db, world: World) -> None:
        self.db, self.world, self.chat = db, world, Chat(db)
        self.now = MONDAY_NOON
        timeutil.set_clock(lambda: self.now)

    # -- time ------------------------------------------------------------------
    def at(self, moment: datetime) -> None:
        self.now = moment if moment.tzinfo else moment.replace(tzinfo=timeutil.local_tz())

    def advance(self, **delta) -> None:
        self.now = self.now + timedelta(**delta)

    # -- messages --------------------------------------------------------------
    def say(self, who: str, text: str = "", media: str | None = None) -> list[str]:
        """A resident or a vendor writes; returns what was sent back to them."""
        return self.chat.say(self.phone(who), text, media)

    def say_all(self, who: str, text: str = "", media: str | None = None) -> list[tuple[str, str]]:
        return self.chat.say_all(self.phone(who), text, media)

    @staticmethod
    def phone(who: str) -> str:
        return VENDOR_PHONES.get(who) or PHONES[who]

    def sent_to(self, who: str, since_id: int = 0) -> list[str]:
        """Texts of the messages actually sent to a person (not the ones still waiting)."""
        self.db.expire_all()
        rows = self.db.scalars(select(m.Outbox).where(m.Outbox.to_phone == self.phone(who), m.Outbox.id > since_id,
                                                      m.Outbox.status == m.OutboxStatus.SENT).order_by(m.Outbox.id))
        return [text_of(row) for row in rows]

    def outbox(self, who: str) -> list[m.Outbox]:
        self.db.expire_all()
        return list(self.db.scalars(select(m.Outbox).where(m.Outbox.to_phone == self.phone(who)).order_by(m.Outbox.id)))

    def last_outbox_id(self) -> int:
        return self.db.scalar(select(m.Outbox.id).order_by(m.Outbox.id.desc()).limit(1)) or 0

    # -- jobs --------------------------------------------------------------------
    def deliver(self) -> int:
        """The outbox_dispatch job."""
        sent = messaging.dispatch_due(self.db, timeutil.utcnow())
        self.db.commit()
        return sent

    def tick(self) -> int:
        """The emergency_escalation_watch job, then the outbox."""
        ran = emergency.tick(self.db, timeutil.utcnow())
        self.db.commit()
        self.deliver()
        return ran

    def job(self, name: str):
        from app.core import scheduler

        result = scheduler.registered_jobs()[name](self.db, timeutil.utcnow())
        self.db.commit()
        self.deliver()
        return result

    # -- reading -----------------------------------------------------------------
    def ticket(self, ticket_id: int | None = None) -> m.Ticket:
        self.db.expire_all()
        if ticket_id is not None:
            return self.db.get(m.Ticket, ticket_id)
        return self.db.scalars(select(m.Ticket).order_by(m.Ticket.id.desc())).first()

    def events(self, ticket_id: int) -> list[str]:
        self.db.expire_all()
        return list(self.db.scalars(select(m.TicketEvent.type).where(m.TicketEvent.ticket_id == ticket_id)
                                    .order_by(m.TicketEvent.id)))


def text_of(row: m.Outbox) -> str:
    payload = row.payload_json or {}
    return payload.get("body") or (payload.get("params") or {}).get("text") or payload.get("caption") or ""


@pytest.fixture
def flow(db, world) -> Flow:
    return Flow(db, world)


@pytest.fixture
def voice():
    return factory.get_voice()
