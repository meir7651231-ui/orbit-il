"""Emergency dispatch (plan 4.5 steps 4-8): message and voice call to the on-call vendor,
the 5 / 10 / 15 minute timers, escalation to the second on-call vendor and then to the
owner and the committee chair, the notice to the committee, and the incident report.

Nothing here uses the language model. The clock is app.core.timeutil.utcnow(), so tests
and the scenario drive it with a simulated clock.

The plan of one emergency is fixed when it starts (start()) and stored in the
`emergency_started` event:

    on-call vendors A, B     0' A: WhatsApp + voice call     5' A: voice call again
                             10' B: WhatsApp + voice call    15' owner + committee chair: voice call
    one on-call vendor A     0' A    5' A again    10' owner + chair
    none available           0' owner + chair

A report from a phone number that is not registered in the building (package 4 opens the
ticket with verified_reporter = False) calls no vendor: anyone who knows an address could
otherwise send a vendor out at night at the building's expense. The owner and the chair
are called at once instead, and they decide.

"Available" means: linked to the building as on-call for the trade (ordered by
on_call_priority), licence and insurance not expired (the owner is alerted about a
skipped vendor), and, on Shabbat or a holiday, vendors.available_shabbat_holidays is true
(app.dispatch.vendor_quality.is_rest_time). Emergencies with no single trade (gas, fire,
injury, a safety hazard) go to the owner and the chair at once; the resident was already
told which emergency service to call (package 4).

tick() runs every minute (job emergency_escalation_watch) and executes the steps that are
due and were not executed yet; each executed step is an `emergency_step` event, so a step
never runs twice. Every attempt is one `emergency_dispatches` row per channel:
    result = accepted    the vendor pressed 1 in the call, or answered on WhatsApp
    result = declined    the vendor pressed another digit or wrote that they cannot come
    result = no_answer   no answer; `escalated_to` says who was tried next
An acceptance at any moment, also after the owner was called, assigns the ticket.

Voice: VoiceProvider.call_and_collect(to, AUDIO_KEY, VOICE_TIMEOUT_SEC). A provider that
answers at once (the mock) decides the attempt immediately; a provider that reports later
does so through POST /webhooks/voice, handled by on_voice_result(). The recording is
app/dispatch/static/audio/emergency_he.mp3 (script in emergency_he.txt); the address is in
the WhatsApp message, not in the recording.

Money: in an emergency the vendor may do, with no prior approval, what stops the danger,
up to buildings.emergency_limit_agorot (plan 4.5 step 7, vendor terms 6.4). That ceiling
is written in the call message and becomes tickets.approved_agorot on acceptance.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters import factory
from app.agent import emergency_detect as ed
from app.agent import handoff
from app.billing import common
from app.core import audit, documents, files
from app.core.models import (
    Building,
    BuildingVendor,
    CommitteeMember,
    CommitteeRole,
    DispatchChannel,
    DispatchResult,
    EmergencyDispatch,
    Person,
    Ticket,
    TicketStatus,
    TicketUrgency,
    Vendor,
)
from app.core.phones import format_phone_local
from app.core.timeutil import ensure_utc, format_datetime, to_local, utcnow
from app.dispatch import notify, tickets, triage, vendor_quality
from app.dispatch import texts as T

log = logging.getLogger(__name__)

AUDIO_KEY = "emergency_he"
VOICE_TIMEOUT_SEC = 30
REDIAL_MINUTE = 5
SECOND_VENDOR_MINUTE = 10
OWNER_MINUTE = 15
ACCEPT_DIGIT = "1"
REPORT_HOUR = 7


# ----------------------------------------------------------------------------
# Who is on call
# ----------------------------------------------------------------------------
def on_call_vendors(db: Session, ticket: Ticket, trade: str | None, now: datetime) -> list[Vendor]:
    """The vendors to call, in order. Skipped ones are recorded on the ticket."""
    if not trade:
        return []
    links = db.scalars(select(BuildingVendor).where(
        BuildingVendor.building_id == ticket.building_id, BuildingVendor.trade == trade,
        BuildingVendor.is_on_call.is_(True)).order_by(BuildingVendor.on_call_priority.nulls_last(), BuildingVendor.id))
    out: list[Vendor] = []
    for link in links:
        vendor = link.vendor
        if vendor is None or vendor in out:
            continue
        if not vendor_quality.is_eligible(vendor):
            vendor_quality.alert_ineligible(db, vendor, ticket.building_id, T.EMERGENCY_CONTEXT, ticket)
            if not vendor.active:
                tickets.add_event(db, ticket, "vendor_skipped", {"vendor_id": vendor.id, "reason": "inactive"})
            continue
        if not vendor.phone_e164:
            tickets.add_event(db, ticket, "vendor_skipped", {"vendor_id": vendor.id, "reason": "no_phone"})
            continue
        if not vendor_quality.is_available_now(vendor, now):
            tickets.add_event(db, ticket, "vendor_skipped", {"vendor_id": vendor.id, "reason": "shabbat_or_holiday"})
            continue
        out.append(vendor)
    return out


def plan_steps(vendors: list[Vendor]) -> list[dict]:
    if not vendors:
        return [{"minute": 0, "target": "owner"}]
    first = vendors[0]
    steps = [{"minute": 0, "target": "vendor", "vendor_id": first.id, "message": True},
             {"minute": REDIAL_MINUTE, "target": "vendor", "vendor_id": first.id, "message": False}]
    if len(vendors) > 1:
        steps.append({"minute": SECOND_VENDOR_MINUTE, "target": "vendor", "vendor_id": vendors[1].id, "message": True})
        steps.append({"minute": OWNER_MINUTE, "target": "owner"})
    else:
        steps.append({"minute": SECOND_VENDOR_MINUTE, "target": "owner"})
    return steps


# ----------------------------------------------------------------------------
# State (read from the events and the emergency_dispatches rows)
# ----------------------------------------------------------------------------
def state(db: Session, ticket_id: int) -> dict | None:
    """The dispatch of one emergency ticket, for the status provider, the dashboard and
    the incident report. None when no dispatch was started."""
    started = tickets.last_event(db, ticket_id, "emergency_started")
    if started is None:
        return None
    data = started.data_json or {}
    executed = sorted({(e.data_json or {}).get("index") for e in tickets.events_of(db, ticket_id, "emergency_step")})
    accepted = tickets.last_event(db, ticket_id, "emergency_accepted")
    eta = tickets.last_event(db, ticket_id, "eta")
    rows = list(db.scalars(select(EmergencyDispatch).where(EmergencyDispatch.ticket_id == ticket_id)
                           .order_by(EmergencyDispatch.id)))
    return {
        "ticket_id": ticket_id, "started_at": ensure_utc(started.at), "kind": data.get("kind"), "trade": data.get("trade"),
        "steps": data.get("steps") or [], "executed": executed,
        "accepted_vendor_id": (accepted.data_json or {}).get("vendor_id") if accepted else None,
        "accepted_at": ensure_utc(accepted.at) if accepted else None,
        "eta_minutes": (eta.data_json or {}).get("minutes") if eta else None,
        "eta_at": ensure_utc(eta.at) if eta else None,
        "owner_called": any(r.vendor_id is None for r in rows),
        "dispatches": [{"id": r.id, "vendor_id": r.vendor_id, "attempt_no": r.attempt_no, "channel": r.channel.value,
                        "started_at": ensure_utc(r.started_at), "result": r.result.value if r.result else None,
                        "escalated_to": r.escalated_to,
                        "minute": int((ensure_utc(r.started_at) - ensure_utc(started.at)).total_seconds() // 60)}
                       for r in rows],
    }


def waiting_for(db: Session, vendor_id: int) -> list[Ticket]:
    """Emergency tickets this vendor was called for that nobody accepted yet."""
    ids = set(db.scalars(select(EmergencyDispatch.ticket_id).where(EmergencyDispatch.vendor_id == vendor_id)))
    out = []
    for ticket_id in sorted(ids, reverse=True):
        ticket = db.get(Ticket, ticket_id)
        if ticket is None or ticket.status in tickets.FINAL or ticket.assigned_vendor_id is not None:
            continue
        if tickets.stage(db, ticket) != TicketStatus.TRIAGED:
            continue
        declined = db.scalar(select(EmergencyDispatch.id).where(
            EmergencyDispatch.ticket_id == ticket_id, EmergencyDispatch.vendor_id == vendor_id,
            EmergencyDispatch.result == DispatchResult.DECLINED).limit(1)) is not None
        if not declined:
            out.append(ticket)
    return out


def _rows(db: Session, ticket: Ticket, vendor_id: int | None, *, open_only: bool = True) -> list[EmergencyDispatch]:
    stmt = select(EmergencyDispatch).where(EmergencyDispatch.ticket_id == ticket.id).order_by(EmergencyDispatch.id)
    stmt = stmt.where(EmergencyDispatch.vendor_id == vendor_id) if vendor_id is not None \
        else stmt.where(EmergencyDispatch.vendor_id.is_not(None))
    rows = list(db.scalars(stmt))
    return [r for r in rows if r.result is None] if open_only else rows


def _close_unanswered(db: Session, ticket: Ticket, escalated_to: str, keep_vendor_id: int | None = None) -> list[int]:
    """Mark the calls that nobody answered as no_answer and note who is tried next.
    Returns the vendors whose calls were closed just now."""
    closed: list[int] = []
    for row in _rows(db, ticket, None, open_only=False):
        if row.vendor_id == keep_vendor_id or row.escalated_to is not None:
            continue
        if row.result is None or row.result == DispatchResult.NO_ANSWER:
            row.result = DispatchResult.NO_ANSWER
            row.escalated_to = escalated_to
            if row.vendor_id not in closed:
                closed.append(row.vendor_id)
    db.flush()
    return closed


def _attempt_no(db: Session, ticket: Ticket) -> int:
    return len(tickets.events_of(db, ticket.id, "emergency_step")) + 1


# ----------------------------------------------------------------------------
# Start
# ----------------------------------------------------------------------------
def start(db: Session, ticket: Ticket, info: dict | None = None, now: datetime | None = None) -> dict:
    """Begin the dispatch of an emergency ticket: fix the plan, tell the committee and
    the owner, and run the first step. Called from the events.on_emergency_reported handler."""
    now = ensure_utc(now or utcnow())
    info = info or {}
    opened = tickets.last_event(db, ticket.id, "opened")
    kind = info.get("kind") or ((opened.data_json or {}).get("kind") if opened else None) or ed.OTHER
    trade = info.get("trade") if "trade" in info else ((opened.data_json or {}).get("trade") if opened else None)
    if trade is None and ticket.category != "other":
        trade = ticket.category
    if ticket.status == TicketStatus.NEW:
        tickets.transition(db, ticket, TicketStatus.TRIAGED, data={"route": "emergency"})
    unverified = info.get("verified_reporter") is False
    vendors = [] if unverified else on_call_vendors(db, ticket, trade, now)
    steps = plan_steps(vendors)
    tickets.add_event(db, ticket, "emergency_started", {"kind": kind, "trade": trade, "steps": steps,
                                                        "vendor_ids": [v.id for v in vendors],
                                                        "unverified_reporter": unverified}, at=now)
    building = db.get(Building, ticket.building_id)
    reporter = db.get(Person, ticket.reporter_person_id) if ticket.reporter_person_id else None
    who = reporter.full_name if reporter else T.UNVERIFIED_REPORTER
    if unverified and reporter:
        who = f"{reporter.full_name}, {T.UNVERIFIED_REPORTER}"
    kind_he = ed.KIND_HE.get(kind, ed.KIND_HE[ed.OTHER])
    first_name = vendors[0].name if vendors else None
    alert = T.committee_emergency(building.address, kind_he, who, tickets.summary(ticket, 300), ticket.id, first_name,
                                  common.ils(building.emergency_limit_agorot))
    notify.to_committee(db, building.id, notify.T_EMERGENCY_ALERT, lambda person: alert,
                        {"building_address": building.address, "kind": kind_he, "reporter_name": who,
                         "description": tickets.summary(ticket, 300), "ticket_id": ticket.id},
                        emergency=True, exclude_phone=info.get("reporter_phone") or (reporter.phone_e164 if reporter else None))
    notify.to_owner(db, "emergency_dispatch",
                    T.owner_emergency(building.address, kind_he, who, format_phone_local(info.get("reporter_phone")
                                      or (reporter.phone_e164 if reporter else None)), tickets.summary(ticket, 300),
                                      ticket.id, first_name),
                    building_id=building.id, emergency=True, detail={"ticket_id": ticket.id, "kind": kind})
    audit.record(db, action="emergency_dispatch_started", entity="tickets", entity_id=ticket.id, building_id=building.id,
                 after={"kind": kind, "trade": trade, "steps": steps})
    run_due(db, ticket, now)
    return state(db, ticket.id)


# ----------------------------------------------------------------------------
# Steps
# ----------------------------------------------------------------------------
def tick(db: Session, now: datetime | None = None) -> int:
    """Run every due step of every emergency that nobody accepted yet. Returns how many
    steps ran. Job emergency_escalation_watch calls it every minute."""
    now = ensure_utc(now or utcnow())
    notify.flush_pending(db, now)            # "who is on the way" messages held back behind the agent's first reply
    ran = 0
    for ticket in db.scalars(select(Ticket).where(Ticket.urgency == TicketUrgency.EMERGENCY,
                                                  Ticket.status == TicketStatus.TRIAGED).order_by(Ticket.id)):
        ran += run_due(db, ticket, now)
    return ran


def run_due(db: Session, ticket: Ticket, now: datetime | None = None) -> int:
    now = ensure_utc(now or utcnow())
    ran = 0
    while True:
        current = state(db, ticket.id)
        if current is None or current["accepted_vendor_id"] is not None or ticket.status != TicketStatus.TRIAGED:
            return ran
        pending = [(i, s) for i, s in enumerate(current["steps"]) if i not in current["executed"]]
        if not pending:
            return ran
        index, step = pending[0]
        if now - current["started_at"] < timedelta(minutes=step["minute"]):
            return ran
        _run_step(db, ticket, index, step, now)
        ran += 1


def _run_step(db: Session, ticket: Ticket, index: int, step: dict, now: datetime) -> None:
    attempt = _attempt_no(db, ticket)
    tickets.add_event(db, ticket, "emergency_step", {"index": index, "minute": step["minute"], "target": step["target"],
                                                     "vendor_id": step.get("vendor_id"), "attempt_no": attempt}, at=now)
    if step["target"] == "owner":
        _call_owner(db, ticket, attempt, now)
        return
    vendor = db.get(Vendor, step["vendor_id"])
    for vendor_id in _close_unanswered(db, ticket, f"vendor:{vendor.id}", keep_vendor_id=vendor.id):
        _note_missed(db, ticket, vendor_id)               # the earlier vendor did not answer: moving on
    _call_vendor(db, ticket, vendor, attempt, with_message=bool(step.get("message")), now=now)


def _voice(to: str) -> tuple[bool, str | None, str | None]:
    """(answered, digits, error). A provider failure counts as no answer."""
    try:
        result = factory.get_voice().call_and_collect(to, AUDIO_KEY, VOICE_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001 - never let a telephony failure stop the escalation
        log.exception("voice call to %s failed", to)
        return False, None, f"{type(exc).__name__}: {exc}"[:300]
    return bool(result.answered), result.digits, None


def _call_vendor(db: Session, ticket: Ticket, vendor: Vendor, attempt: int, *, with_message: bool, now: datetime) -> None:
    building = db.get(Building, ticket.building_id)
    if with_message:
        contact = triage.contact_person(db, ticket)
        kind = (tickets.last_event(db, ticket.id, "emergency_started").data_json or {}).get("kind")
        text = T.emergency_call(vendor.name, building.address, building.city, ed.KIND_HE.get(kind, ed.KIND_HE[ed.OTHER]),
                                tickets.summary(ticket, 300), ticket.id,
                                contact.full_name if contact else None,
                                format_phone_local(contact.phone_e164) if contact else None,
                                common.ils(building.emergency_limit_agorot))
        notify.to_vendor(db, vendor, notify.T_EMERGENCY_CALL, text,
                         {"vendor_name": vendor.name, "building_address": f"{building.address}, {building.city}",
                          "kind": ed.KIND_HE.get(kind, ed.KIND_HE[ed.OTHER]), "description": tickets.summary(ticket, 300),
                          "ticket_id": ticket.id, "limit": common.ils(building.emergency_limit_agorot)},
                         building_id=building.id, ticket=ticket, about="emergency", emergency=True)
        db.add(EmergencyDispatch(ticket_id=ticket.id, vendor_id=vendor.id, attempt_no=attempt,
                                 channel=DispatchChannel.WHATSAPP, started_at=now))
    call = EmergencyDispatch(ticket_id=ticket.id, vendor_id=vendor.id, attempt_no=attempt, channel=DispatchChannel.VOICE,
                             started_at=now)
    db.add(call)
    db.flush()
    answered, digits, error = _voice(vendor.phone_e164)
    if error:
        tickets.add_event(db, ticket, "voice_error", {"vendor_id": vendor.id, "error": error})
    if answered and (digits or "").strip().startswith(ACCEPT_DIGIT):
        accept(db, ticket, vendor, channel="voice", now=now)
    elif answered and (digits or "").strip():
        decline(db, ticket, vendor, channel="voice", now=now)
    else:
        call.result = DispatchResult.NO_ANSWER
        db.flush()


def _note_missed(db: Session, ticket: Ticket, vendor_id: int) -> None:
    """Obstacle 8: an on-call vendor who did not answer two emergencies in a row is to be replaced."""
    db.flush()
    vendor_quality.update_rating(db, vendor_id)
    missed = vendor_quality.consecutive_missed_calls(db, vendor_id)
    if missed >= vendor_quality.MISSED_CALLS_TO_REPLACE:
        vendor = db.get(Vendor, vendor_id)
        notify.to_owner(db, "on_call_vendor_unreliable", T.owner_on_call_unreliable(vendor.name, missed),
                        building_id=ticket.building_id, detail={"vendor_id": vendor_id, "missed": missed},
                        dedupe_key=f"on_call_unreliable:{vendor_id}:{ticket.id}")


def chair_of(db: Session, building_id: int) -> Person | None:
    """The main committee member (plan 4.5 step 6): the chair, else the first approver."""
    chair = db.scalars(select(Person).join(CommitteeMember, CommitteeMember.person_id == Person.id)
                       .where(CommitteeMember.building_id == building_id, CommitteeMember.role == CommitteeRole.CHAIR)
                       .order_by(CommitteeMember.id)).first()
    if chair is not None:
        return chair
    people = notify.committee_people(db, building_id)
    return people[0] if people else None


def _call_owner(db: Session, ticket: Ticket, attempt: int, now: datetime) -> None:
    """Nobody on call answered (or nobody is on call): voice call and message to the owner
    and to the committee chair; the ticket is escalated."""
    building = db.get(Building, ticket.building_id)
    for vendor_id in _close_unanswered(db, ticket, "owner"):
        _note_missed(db, ticket, vendor_id)
    called = [r.vendor_id for r in _rows(db, ticket, None, open_only=False)]
    names = [db.get(Vendor, vendor_id).name for vendor_id in dict.fromkeys(called)]
    text = T.owner_emergency_unanswered(building.address, ticket.id, tickets.summary(ticket, 300), names)
    notify.to_owner(db, "emergency_unanswered", text, building_id=building.id, emergency=True,
                    detail={"ticket_id": ticket.id, "vendors_called": list(dict.fromkeys(called))})
    chair = chair_of(db, building.id)
    targets: list[tuple[str, Person]] = [("owner", p) for p in handoff.owner_people(db)]
    if chair is not None and chair.phone_e164 and all(p.id != chair.id for _, p in targets):
        targets.append(("committee", chair))
        notify.to_committee(db, building.id, notify.T_COMMITTEE_UPDATE, lambda person: T.committee_emergency_unanswered(
            building.address, ticket.id, names), {"building_address": building.address, "ticket_id": ticket.id,
                                                  "update_text": T.COMMITTEE_UNANSWERED_SHORT},
                            emergency=True, people=[chair])
    for role, person in targets:
        row = EmergencyDispatch(ticket_id=ticket.id, vendor_id=None, attempt_no=attempt, channel=DispatchChannel.VOICE,
                                started_at=now, escalated_to=f"{role}:person:{person.id}")
        db.add(row)
        db.flush()
        answered, digits, error = _voice(person.phone_e164)
        row.result = DispatchResult.ACCEPTED if answered and (digits or "").strip().startswith(ACCEPT_DIGIT) \
            else DispatchResult.NO_ANSWER
        if error:
            tickets.add_event(db, ticket, "voice_error", {"person_id": person.id, "error": error})
    tickets.escalate(db, ticket, "emergency_unanswered" if names else "emergency_no_on_call")
    notify.to_reporters(db, ticket, notify.T_TICKET_UPDATE,
                        lambda person: T.reporter_emergency_owner(person.full_name, ticket.id, tried=bool(names)),
                        {"ticket_summary": tickets.summary(ticket), "status_text": T.REPORTER_OWNER_SHORT,
                         "detail_text": T.REPORTER_OWNER_DETAIL}, emergency=True)
    db.flush()


# ----------------------------------------------------------------------------
# Answers
# ----------------------------------------------------------------------------
def accept(db: Session, ticket: Ticket, vendor: Vendor, *, channel: str, eta_minutes: int | None = None,
           now: datetime | None = None) -> bool:
    """The vendor is coming. False when another vendor already took the call."""
    now = ensure_utc(now or utcnow())
    if ticket.assigned_vendor_id is not None or ticket.status in tickets.FINAL:
        return ticket.assigned_vendor_id == vendor.id
    mine = _rows(db, ticket, vendor.id, open_only=False)
    if not mine:
        return False
    target = next((r for r in reversed(mine) if r.channel.value == channel), mine[-1])
    target.result = DispatchResult.ACCEPTED
    for row in mine:
        if row is not target and row.result is None:
            row.result = DispatchResult.ACCEPTED
    _close_unanswered(db, ticket, f"vendor:{vendor.id}", keep_vendor_id=vendor.id)
    started = tickets.last_event(db, ticket.id, "emergency_started")
    minute = int((now - ensure_utc(started.at)).total_seconds() // 60) if started else 0
    tickets.add_event(db, ticket, "emergency_accepted", {"vendor_id": vendor.id, "channel": channel, "minute": minute},
                      f"vendor:{vendor.id}", at=now)
    building = db.get(Building, ticket.building_id)
    triage.assign(db, ticket, vendor, approved_agorot=building.emergency_limit_agorot, basis="emergency_limit",
                  actor=f"vendor:{vendor.id}")
    notify.to_reporters(db, ticket, notify.T_TICKET_UPDATE,
                        lambda person: T.reporter_vendor_coming(person.full_name, ticket.id, vendor.name, None),
                        {"ticket_summary": tickets.summary(ticket), "status_text": T.REPORTER_COMING_SHORT,
                         "detail_text": vendor.name}, emergency=True)
    notify.to_committee(db, building.id, notify.T_COMMITTEE_UPDATE,
                        lambda person: T.committee_emergency_accepted(building.address, ticket.id, vendor.name, minute),
                        {"building_address": building.address, "ticket_id": ticket.id,
                         "update_text": T.committee_accepted_short(vendor.name)}, emergency=True)
    if eta_minutes is not None:
        set_eta(db, ticket, eta_minutes, now=now)
    return True


def set_eta(db: Session, ticket: Ticket, minutes: int, now: datetime | None = None) -> None:
    """The vendor said in how many minutes they arrive: record it and tell the reporters."""
    now = ensure_utc(now or utcnow())
    minutes = max(1, min(int(minutes), 24 * 60))
    tickets.add_event(db, ticket, "eta", {"minutes": minutes, "vendor_id": ticket.assigned_vendor_id},
                      f"vendor:{ticket.assigned_vendor_id}", at=now)
    vendor = db.get(Vendor, ticket.assigned_vendor_id)
    notify.to_reporters(db, ticket, notify.T_TICKET_UPDATE,
                        lambda person: T.reporter_vendor_coming(person.full_name, ticket.id, vendor.name, minutes),
                        {"ticket_summary": tickets.summary(ticket), "status_text": T.REPORTER_COMING_SHORT,
                         "detail_text": T.eta_text(minutes)}, emergency=True)


def decline(db: Session, ticket: Ticket, vendor: Vendor, *, channel: str, now: datetime | None = None) -> None:
    """The vendor cannot come: do not wait for the timer, go to the next step now."""
    now = ensure_utc(now or utcnow())
    for row in _rows(db, ticket, vendor.id):
        row.result = DispatchResult.DECLINED
    db.flush()
    tickets.add_event(db, ticket, "emergency_declined", {"vendor_id": vendor.id, "channel": channel},
                      f"vendor:{vendor.id}", at=now)
    current = state(db, ticket.id)
    if current is None or ticket.status != TicketStatus.TRIAGED or ticket.assigned_vendor_id is not None:
        return
    for index, step in enumerate(current["steps"]):
        if index in current["executed"]:
            continue
        if step.get("vendor_id") == vendor.id:              # the redial to the same vendor is pointless now
            tickets.add_event(db, ticket, "emergency_step", {"index": index, "minute": step["minute"], "skipped": True,
                                                             "target": "vendor", "vendor_id": vendor.id}, at=now)
            continue
        _run_step(db, ticket, index, step, now)
        break


def on_voice_result(db: Session, result: dict) -> bool:
    """hooks.on_voice_result handler: a key press that arrives after the call
    (POST /webhooks/voice). True when it belonged to an open emergency."""
    phone = result.get("to")
    if not phone:
        return False
    for vendor in db.scalars(select(Vendor).where(Vendor.phone_e164 == phone)):
        for ticket in waiting_for(db, vendor.id):
            digits = (result.get("digits") or "").strip()
            if result.get("answered") and digits.startswith(ACCEPT_DIGIT):
                accept(db, ticket, vendor, channel="voice")
            elif result.get("answered") and digits:
                decline(db, ticket, vendor, channel="voice")
            else:
                return False
            return True
    return _owner_voice_result(db, phone, result)


def _owner_voice_result(db: Session, phone: str, result: dict) -> bool:
    """ADDITION (package 8): with an asynchronous voice provider the owner's (or the chair's) key
    press also arrives here. Mark their latest escalation call as answered, for the incident report."""
    digits = (result.get("digits") or "").strip()
    if not (result.get("answered") and digits.startswith(ACCEPT_DIGIT)):
        return False
    person = db.scalar(select(Person).where(Person.phone_e164 == phone))
    if person is None:
        return False
    since = utcnow() - timedelta(hours=2)
    row = db.scalars(select(EmergencyDispatch).where(
        EmergencyDispatch.vendor_id.is_(None), EmergencyDispatch.channel == DispatchChannel.VOICE,
        EmergencyDispatch.started_at >= since, EmergencyDispatch.escalated_to.like(f"%:person:{person.id}"))
        .order_by(EmergencyDispatch.id.desc())).first()
    if row is None:
        return False
    row.result = DispatchResult.ACCEPTED
    db.flush()
    return True


def forward_detail(db: Session, ticket: Ticket, text: str) -> None:
    """More information from the reporter (the answer to "where?") goes to whoever is
    handling the emergency: the vendor who accepted, else every vendor called so far."""
    if not text.strip():
        return
    if ticket.assigned_vendor_id:
        vendors = [db.get(Vendor, ticket.assigned_vendor_id)]
    else:
        ids = dict.fromkeys(r.vendor_id for r in _rows(db, ticket, None, open_only=False)
                            if r.result != DispatchResult.DECLINED)
        vendors = [db.get(Vendor, vendor_id) for vendor_id in ids]
    building = db.get(Building, ticket.building_id)
    for vendor in vendors:
        notify.to_vendor(db, vendor, notify.T_EMERGENCY_CALL, T.emergency_detail(ticket.id, building.address, text),
                         {"vendor_name": vendor.name, "building_address": building.address, "kind": T.DETAIL_KIND,
                          "description": text[:300], "ticket_id": ticket.id,
                          "limit": common.ils(building.emergency_limit_agorot)},
                         building_id=building.id, emergency=True)


# ----------------------------------------------------------------------------
# Incident report (plan 4.5 step 8): to the committee, the next morning
# ----------------------------------------------------------------------------
def incident_data(db: Session, ticket_id: int) -> dict:
    ticket = tickets.get(db, ticket_id)
    current = state(db, ticket_id)
    if current is None:
        raise LookupError(f"ticket {ticket_id} has no emergency dispatch")
    building = db.get(Building, ticket.building_id)
    lines = []
    for row in current["dispatches"]:
        vendor = db.get(Vendor, row["vendor_id"]) if row["vendor_id"] else None
        lines.append({**row, "who": vendor.name if vendor else T.escalation_target_he(row["escalated_to"])})
    accepted = db.get(Vendor, current["accepted_vendor_id"]) if current["accepted_vendor_id"] else None
    return {"ticket_id": ticket.id, "building_id": building.id, "building_address": building.address,
            "kind_he": ed.KIND_HE.get(current["kind"], ed.KIND_HE[ed.OTHER]), "summary": tickets.summary(ticket, 300),
            "reporters": [p.full_name for p in tickets.reporters(db, ticket)],
            "started_at": current["started_at"], "accepted_vendor": accepted.name if accepted else None,
            "accepted_at": current["accepted_at"], "eta_minutes": current["eta_minutes"],
            "owner_called": current["owner_called"], "status": ticket.status.value, "attempts": lines,
            "emergency_limit_agorot": building.emergency_limit_agorot}


def incident_report_pdf(db: Session, ticket_id: int) -> str:
    """Render the incident report and return its storage key."""
    data = incident_data(db, ticket_id)
    rows = [[f"{line['minute']}", format_datetime(line["started_at"]), line["who"], T.CHANNEL_HE[line["channel"]],
             T.RESULT_HE.get(line["result"], "ממתין")] for line in data["attempts"]]
    outcome = (T.incident_outcome_accepted(data["accepted_vendor"], format_datetime(data["accepted_at"]), data["eta_minutes"])
               if data["accepted_vendor"] else T.INCIDENT_OUTCOME_OWNER if data["owner_called"] else T.INCIDENT_OUTCOME_OPEN)
    body = [f"<h1>דוח אירוע חירום: קריאה מספר {data['ticket_id']}</h1>",
            f"<p>{escape(data['building_address'])}. {escape(data['kind_he'])}.</p>",
            f"<p>התיאור שנמסר: {escape(data['summary'])}</p>",
            f"<p>דיווח: {escape(', '.join(data['reporters']) or 'לא ידוע')}. הדיווח התקבל: {format_datetime(data['started_at'])}.</p>",
            "<h2>מהלך ההזעקה</h2>",
            common.html_table(["דקה", "מועד", "אל מי", "ערוץ", "תוצאה"], rows),
            f"<h2>תוצאה</h2><p>{escape(outcome)}</p>",
            f"<p>{escape(T.incident_limit_note(common.ils(data['emergency_limit_agorot'])))}</p>"]
    pdf = documents.html_to_pdf("".join(body), title=f"דוח אירוע חירום, קריאה {ticket_id}")
    key = files.building_key(data["building_id"], "incidents", f"ticket-{ticket_id}-incident.pdf")
    files.get_storage().save(key, pdf)
    return key


def send_incident_reports(db: Session, now: datetime | None = None) -> list[int]:
    """Every emergency whose dispatch started before today (local) and has no report yet:
    build the report and send it to the committee. Run by the morning job."""
    now = ensure_utc(now or utcnow())
    sent: list[int] = []
    for ticket in db.scalars(select(Ticket).where(Ticket.urgency == TicketUrgency.EMERGENCY).order_by(Ticket.id)):
        started = tickets.last_event(db, ticket.id, "emergency_started")
        if started is None or tickets.has_event(db, ticket.id, "incident_report"):
            continue
        began = to_local(started.at)
        due = began.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)
        if due <= began:
            due += timedelta(days=1)
        if to_local(now) < due:
            continue                                        # the report goes out on the first morning after the event
        key = incident_report_pdf(db, ticket.id)
        data = incident_data(db, ticket.id)
        building = db.get(Building, ticket.building_id)
        notify.to_committee(db, building.id, notify.T_COMMITTEE_UPDATE,
                            lambda person, d=data: T.incident_report_message(person.full_name, d["building_address"], d["ticket_id"],
                                                                             d["kind_he"], d["accepted_vendor"], d["owner_called"]),
                            {"building_address": building.address, "ticket_id": ticket.id,
                             "update_text": T.INCIDENT_REPORT_SHORT},
                            file_path=key, caption=T.incident_caption(ticket.id))
        tickets.add_event(db, ticket, "incident_report", {"file_path": key}, at=now)
        sent.append(ticket.id)
    return sent
