"""Weather warnings -> one preparation run per building and warning."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.adapters import factory
from app.adapters._http import HttpResponse
from app.adapters.base import WeatherWarningItem, WeatherWarningProvider
from app.adapters.ims_weather import ImsWeather, parse_feed, parse_item
from app.core import models as m
from app.core import scheduler, timeutil
from app.core.config import reset_settings_cache
from app.foresight import areas, weather
from tests.conftest import make_building, make_user

FEED = Path(__file__).resolve().parents[1] / "adapters" / "fixtures" / "ims" / "rssAlert_general_country_he.xml"
NOW = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)            # Thursday 18:00 local, inside the sending window


def warning(hazard="flood", level="orange", where="במישור החוף המרכזי והדרומי ובשפלה", start=datetime(2026, 12, 4, 0, 0, tzinfo=UTC),
            hours=20, ident="w1", advance=True) -> WeatherWarningItem:
    return WeatherWarningItem(external_id=ident, hazard=hazard, level=level, advance=advance, title="הצפות", text="טקסט",
                              areas_text=where, starts_at=start, ends_at=start + timedelta(hours=hours), published_at=NOW)


@pytest.fixture
def world(db):
    a = make_building(db, "אלף")                               # תל אביב -> coast_central
    b = make_building(db, "בית")
    b.city = "צפת"
    committee = make_user(db, "committee", a, "ועד א")
    admin = make_user(db, "admin", None, "מנהל")
    plumber = m.Vendor(name="אינסטלטור", trade="plumbing", phone_e164="+972521110009", active=True)
    db.add(plumber)
    db.flush()
    db.add(m.BuildingVendor(building_id=a.id, vendor_id=plumber.id, trade="plumbing", is_default=True))
    weather.save(db, a.id, enabled=True, min_level="orange", notify_residents=False, area_keys=None, person_id=admin.person_id,
                 task_choices={"gutters": {"enabled": True, "trade": "plumbing"}, "pumps": {"enabled": True, "trade": "plumbing"},
                               "roof_items": {"enabled": True, "trade": "other"}})
    db.commit()
    timeutil.set_clock(lambda: NOW)
    return {"a": a, "b": b, "committee": committee, "admin": admin, "plumber": plumber}


def texts(db, phone: str) -> list[str]:
    return [(r.payload_json.get("params") or {}).get("text", "") for r in db.scalars(select(m.Outbox).where(m.Outbox.to_phone == phone).order_by(m.Outbox.id))]


def phone_of(db, user) -> str:
    return db.get(m.Person, user.person_id).phone_e164


# ---- the real feed -------------------------------------------------------------------------
def test_the_recorded_feed_of_the_meteorological_service_is_parsed():
    """The fixture is the real countrywide feed, fetched once on 4.12.2026 (no test opens a socket)."""
    items = parse_feed(FEED.read_bytes())
    assert len(items) == 8 and len({i.external_id for i in items}) == 8
    orange = next(i for i in items if i.hazard == "flood" and i.level == "orange")
    assert orange.advance is True and orange.areas_text == "במישור החוף המרכזי והדרומי ובשפלה"
    assert (orange.starts_at, orange.ends_at) == (datetime(2026, 12, 4, 0, 0, tzinfo=UTC), datetime(2026, 12, 4, 20, 0, tzinfo=UTC))
    assert [i.hazard for i in items] == ["flood", "flood", "flood", "other", "other", "storm", "other", "other"]
    sea = items[3]
    assert sea.advance is False and (sea.starts_at.day, sea.ends_at.day) == (3, 4), "a range over two days"
    assert areas.matches(["coast_central"], orange.areas_text) and areas.matches(["coast_south"], orange.areas_text)
    assert areas.matches(["shfela"], orange.areas_text) and not areas.matches(["galilee_upper", "carmel"], orange.areas_text)


def test_an_item_that_does_not_fit_the_pattern_triggers_nothing_and_a_hostile_feed_is_refused():
    odd = parse_item("g", "משהו עודכן ב-01/01 10:00", "<p>טקסט חופשי בלי מבנה</p>", "Fri, 01 Jan 2027 08:00:00 GMT")
    assert odd.hazard == "other" and odd.starts_at is None
    wrap = parse_item("g", "הצפות עודכן ב-31/12 10:00", "אזהרה אדומה על הצפות בשרון מ-31/12 ב-22 עד 01/01 ב-06", "Thu, 31 Dec 2026 08:00:00 GMT")
    assert wrap.ends_at == datetime(2027, 1, 1, 4, 0, tzinfo=UTC) and wrap.level == "red" and wrap.advance is False
    from app.adapters._http import ProviderError

    with pytest.raises(ProviderError):
        parse_feed(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>')
    with pytest.raises(ProviderError):
        parse_feed(b"<html>maintenance")


def test_the_real_adapter_reads_the_configured_address_with_a_generic_client_name():
    calls = []

    class Transport:
        def request(self, method, url, *, headers=None, body=None, timeout=15.0):
            calls.append((method, url, headers))
            return HttpResponse(200, {"content-type": "text/xml"}, FEED.read_bytes())

    provider = ImsWeather(Transport())
    assert isinstance(provider, WeatherWarningProvider) and isinstance(factory.get_weather(), WeatherWarningProvider)
    assert len(provider.fetch_warnings()) == 8
    method, url, headers = calls[0]
    assert method == "GET" and url.startswith("https://ims.gov.il/") and headers["User-Agent"] == "feed-reader/1.0"


# ---- the run -------------------------------------------------------------------------------
def test_a_relevant_warning_runs_the_checklist_once_tells_committee_and_owner_and_opens_the_opted_in_tasks(db, world):
    factory.get_weather().set_warnings([warning()])
    assert weather.poll(db, NOW)["runs"] == 1
    db.commit()
    run = db.scalars(select(m.WeatherRun)).one()
    assert (run.building_id, run.hazard, run.event_date, run.level) == (world["a"].id, "flood", date(2026, 12, 4), "orange")
    tickets = list(db.scalars(select(m.Ticket).order_by(m.Ticket.id)))
    assert [t.category for t in tickets] == ["plumbing", "plumbing"], "gutters and pumps; the roof task is for wind"
    assert run.ticket_ids_json == [t.id for t in tickets] and all(t.building_id == world["a"].id for t in tickets)
    assert all(t.urgency == m.TicketUrgency.NORMAL and t.status != m.TicketStatus.NEW for t in tickets), "ordinary tickets, triaged"
    committee = texts(db, phone_of(db, world["committee"]))
    assert len(committee) == 1 and "התראה מוקדמת כתומה על הצפות ושיטפונות" in committee[0] and "מה המערכת עושה" in committee[0]
    assert "ממתינה להצעת מחיר ולאישור הנציגות" in committee[0] and "לא נשלחה הודעה לדיירים" in committee[0]
    assert any("התראה מוקדמת כתומה" in t for t in texts(db, phone_of(db, world["admin"])))
    assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.priority == "emergency")) == 0
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "weather_preparation_run")) == 1


def test_re_running_and_re_published_updates_of_the_same_event_do_nothing_more(db, world):
    provider = factory.get_weather()
    provider.set_warnings([warning()])
    weather.poll(db, NOW)
    db.commit()
    before = (db.scalar(select(func.count()).select_from(m.Ticket)), db.scalar(select(func.count()).select_from(m.Outbox)))
    for _ in range(3):
        weather.poll(db, NOW + timedelta(minutes=15))
    provider.set_warnings([warning(), warning(ident="w1-update", hours=22), warning(ident="w1-yellow", level="yellow")])
    weather.poll(db, NOW + timedelta(minutes=30))
    db.commit()
    assert (db.scalar(select(func.count()).select_from(m.Ticket)), db.scalar(select(func.count()).select_from(m.Outbox))) == before
    assert db.scalar(select(func.count()).select_from(m.WeatherRun)) == 1 and db.scalar(select(func.count()).select_from(m.WeatherWarning)) == 3


def test_a_higher_level_for_the_same_event_sends_one_update_and_no_new_tasks(db, world):
    provider = factory.get_weather()
    provider.set_warnings([warning()])
    weather.poll(db, NOW)
    tickets_before = db.scalar(select(func.count()).select_from(m.Ticket))
    provider.set_warnings([warning(), warning(ident="w-red", level="red", advance=False)])
    weather.poll(db, NOW)
    weather.poll(db, NOW)
    db.commit()
    committee = texts(db, phone_of(db, world["committee"]))
    assert len(committee) == 2 and "רמת האזהרה עלתה" in committee[1] and "אזהרה אדומה" in committee[1]
    assert db.scalar(select(func.count()).select_from(m.Ticket)) == tickets_before
    assert db.scalars(select(m.WeatherRun)).one().level == "red"


def test_the_next_day_and_another_hazard_are_new_runs_but_an_open_task_is_not_opened_twice(db, world):
    provider = factory.get_weather()
    provider.set_warnings([warning()])
    weather.poll(db, NOW)
    provider.set_warnings([warning(ident="w2", start=datetime(2026, 12, 5, 0, 0, tzinfo=UTC)),
                           warning(ident="w3", hazard="wind", where="בכל הארץ")])
    weather.poll(db, NOW)
    db.commit()
    assert db.scalar(select(func.count()).select_from(m.WeatherRun).where(m.WeatherRun.building_id == world["a"].id)) == 3
    by_task = [((db.scalars(select(m.TicketEvent).where(m.TicketEvent.ticket_id == t.id, m.TicketEvent.type == "opened")).first()).data_json or {}).get("weather_task")
               for t in db.scalars(select(m.Ticket).order_by(m.Ticket.id))]
    assert by_task == ["gutters", "pumps", "roof_items"], "the second flood day found the two plumbing tickets still open"
    assert any("כבר יש קריאה פתוחה" in t for t in texts(db, phone_of(db, world["committee"])))


def test_warnings_that_are_irrelevant_weaker_elsewhere_or_over_trigger_nothing(db, world):
    factory.get_weather().set_warnings([
        warning(ident="sea", hazard="other", where="בכל הארץ"), warning(ident="yellow", level="yellow"),
        warning(ident="north", where="בעמק החולה ובגולן"), warning(ident="past", start=NOW - timedelta(hours=30), hours=6)])
    assert weather.poll(db, NOW) == {"warnings": 4, "relevant": 2, "runs": 0}
    assert db.scalar(select(func.count()).select_from(m.WeatherRun)) == 0 and db.scalar(select(func.count()).select_from(m.Ticket)) == 0
    assert db.scalar(select(func.count()).select_from(m.Outbox)) == 0


def test_buildings_are_matched_by_their_own_area_and_never_see_each_others_runs(db, world):
    factory.get_weather().set_warnings([warning(ident="n", where="בהרי הצפון ובגולן", hazard="snow")])
    weather.poll(db, NOW)
    db.commit()
    run = db.scalars(select(m.WeatherRun)).one()
    assert run.building_id == world["b"].id, "צפת is in the upper Galilee; תל אביב is not"
    assert weather.recent(db, world["a"].id) == [] and len(weather.recent(db, world["b"].id)) == 1
    assert "לא הוגדרו משימות הכנה" in weather.recent(db, world["b"].id)[0]["summary"]
    assert db.scalar(select(func.count()).select_from(m.Ticket)) == 0, "no task is on by default"


def test_a_building_in_an_unlisted_city_gets_no_run_until_the_owner_sets_its_area(db, world):
    world["b"].city = "יישוב שלא ברשימה"
    db.commit()
    factory.get_weather().set_warnings([warning(where="בכל הארץ", hazard="wind", ident="all")])
    weather.poll(db, NOW)
    weather.poll(db, NOW)
    db.commit()
    assert [r.building_id for r in db.scalars(select(m.WeatherRun))] == [world["a"].id]
    owner = texts(db, phone_of(db, world["admin"]))
    assert sum("לא ידוע לאיזה אזור" in t for t in owner) == 1, "told once"
    weather.save(db, world["b"].id, enabled=True, min_level="orange", notify_residents=False, task_choices={},
                 area_keys=["galilee_upper", "nonsense"], person_id=world["admin"].person_id)
    assert weather.view(db, world["b"])["areas"] == ["galilee_upper"] and weather.view(db, world["b"])["areas_source"] == "owner"
    factory.get_weather().set_warnings([warning(where="בכל הארץ", hazard="wind", ident="all2", start=datetime(2026, 12, 6, 0, 0, tzinfo=UTC))])
    weather.poll(db, NOW)
    assert world["b"].id in [r.building_id for r in db.scalars(select(m.WeatherRun))]


def test_a_task_beyond_the_instant_limit_waits_for_the_committee_like_any_ticket(db, world):
    """No contract and no price basis: the ticket asks for a quote and nothing is ordered."""
    factory.get_weather().set_warnings([warning()])
    weather.poll(db, NOW)
    db.commit()
    for ticket in db.scalars(select(m.Ticket)):
        assert ticket.status == m.TicketStatus.AWAITING_QUOTES and ticket.approved_by_person_id is None and ticket.assigned_vendor_id is None
    assert db.scalar(select(func.count()).select_from(m.TicketEvent).where(m.TicketEvent.type == "work_order_sent")) == 0
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 0


def test_under_a_service_contract_the_task_goes_straight_to_the_contract_vendor(db, world):
    link = db.scalars(select(m.BuildingVendor)).one()
    link.contract_monthly_agorot, link.contract_end_date = 80_000, date(2027, 12, 31)
    db.commit()
    factory.get_weather().set_warnings([warning()])
    weather.poll(db, NOW)
    db.commit()
    assert {t.assigned_vendor_id for t in db.scalars(select(m.Ticket))} == {world["plumber"].id}
    assert all(t.approved_agorot == 0 for t in db.scalars(select(m.Ticket)))


def test_residents_hear_only_when_the_committee_switched_it_on_and_never_those_who_asked_to_be_removed(db, world):
    residents = list(db.scalars(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id).join(m.Unit, m.Unit.id == m.UnitPerson.unit_id)
                                .where(m.Unit.building_id == world["a"].id)))
    factory.get_weather().set_warnings([warning()])
    weather.poll(db, NOW)
    assert all(texts(db, p.phone_e164) == [] for p in residents), "off by default"
    residents[0].comms_level = m.CommsLevel.ESSENTIAL_ONLY
    config = weather.view(db, world["a"])
    weather.save(db, world["a"].id, enabled=True, min_level="orange", notify_residents=True, area_keys=None, person_id=None,
                 task_choices={t["key"]: {"enabled": t["enabled"], "trade": t["trade"]} for t in config["tasks"]})
    factory.get_weather().set_warnings([warning(ident="w2", start=datetime(2026, 12, 6, 0, 0, tzinfo=UTC))])
    weather.poll(db, NOW)
    db.commit()
    rows = {p.id: db.scalars(select(m.Outbox).where(m.Outbox.to_phone == p.phone_e164)).all() for p in residents}
    assert [r.status.value for r in rows[residents[0].id]] == ["suppressed"]
    assert all(len(rows[p.id]) == 1 and rows[p.id][0].status.value == "sent" for p in residents[1:])
    assert "צפויים הצפות ושיטפונות" in texts(db, residents[1].phone_e164)[0]


def test_a_warning_on_shabbat_waits_for_the_sending_window_and_is_never_an_emergency(db, world):
    saturday_night = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)          # Saturday 03:00 local
    timeutil.set_clock(lambda: saturday_night)
    factory.get_weather().set_warnings([warning(start=datetime(2026, 12, 5, 4, 0, tzinfo=UTC), level="red", advance=False)])
    weather.poll(db, saturday_night)
    db.commit()
    rows = list(db.scalars(select(m.Outbox)))
    assert rows and all(r.status.value == "queued" and r.priority.value == "normal" for r in rows)
    assert {timeutil.to_local(r.not_before).strftime("%a %H:%M") for r in rows} == {"Sun 08:00"}
    assert db.scalar(select(func.count()).select_from(m.WeatherRun)) == 1, "the run itself (and its tickets) is not delayed"


def test_the_scheduled_job_is_off_by_default_runs_once_per_quarter_hour_and_survives_a_dead_feed(db, world, monkeypatch):
    provider = factory.get_weather()
    provider.set_warnings([warning()])
    assert scheduler.run_scheduled("weather_warnings_poll", NOW) is True and provider.calls == 0, "WEATHER_POLL_ENABLED is false"
    monkeypatch.setenv("WEATHER_POLL_ENABLED", "true")
    reset_settings_cache()
    later = NOW + timedelta(minutes=15)
    assert scheduler.run_scheduled("weather_warnings_poll", later) is True
    assert scheduler.run_scheduled("weather_warnings_poll", later + timedelta(minutes=5)) is False, "the same quarter hour"
    assert provider.calls == 1 and db.scalar(select(func.count()).select_from(m.WeatherRun)) == 1
    provider.fail = True
    assert scheduler.run_scheduled("weather_warnings_poll", later + timedelta(minutes=15)) is True
    assert scheduler.run_scheduled("weather_warnings_poll", later + timedelta(minutes=30)) is True
    db.rollback()
    assert db.scalar(select(func.count()).select_from(m.Job).where(m.Job.status == "failed")) == 0
    assert sum("הזנת אזהרות מזג האוויר" in t for t in texts(db, phone_of(db, world["admin"]))) == 1, "one alert a day"
    reset_settings_cache()
