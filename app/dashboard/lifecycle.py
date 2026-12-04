"""The end of things (package 8): leaving the service, anonymising, deleting old leads.

Plan 4.8 (offboarding), 2.6 ("מחיקה/התממה של נתוני דיירים 90 יום אחרי סיום ההתקשרות, למעט
רשומות כספיות שנשמרות 7 שנים") and the promise of 07-sales/landing/privacy.html (a lead's
details are deleted within LEAD_RETENTION_MONTHS).

    activate_building(db, building_id)               the building goes live: active, first month free,
                                                     charges created, the welcome message with the
                                                     privacy notice sent to every resident (4.1 steps 10-12)
    give_notice(db, building_id, by_person_id=...)   the committee cancels: status `offboarding`,
                                                     end_date = today + OFFBOARDING_NOTICE_DAYS,
                                                     residents and committee are told (4.8 steps 1, 5)
    close_building(db, building_id)                  on the end date: standing charges cancelled,
                                                     hand-over ZIP built and sent to the committee,
                                                     status `closed` (4.8 steps 4-5)
    anonymize_building(db, building_id)              ANONYMIZE_AFTER_DAYS after end_date (4.8 step 7)
    purge_expired_leads(db)                          leads older than LEAD_RETENTION_MONTHS

Scheduled (app.core.scheduler): `anonymize_closed_buildings` (daily, plan 5.4) closes the
buildings whose end date has come and anonymises those whose 90 days have passed;
`purge_expired_leads` (daily, ADDITION to 5.4, docs/changes.md) deletes old leads.
The owner runs these from the dashboard (package 9: app/dashboard/routes_admin_setup.py, the
"הפעלת הבניין" and "סיום התקשרות" screens); `python -m app.dashboard.lifecycle ...` does the same.

WHAT ANONYMISATION DOES, and what it keeps (a decision made here; the retention period itself
is marked "לא אומת" in the plan and waits for the lawyer and the accountant):

  anonymised / deleted (personal, not accounting)
    persons            name -> "דייר לשעבר <id>", phone, email, opt-in: removed. Only people whose
                       every link (apartment, committee seat) is in buildings already anonymised;
                       the company owner and people of other buildings are never touched
    users              deactivated, sessions revoked
    conversations      text of every message, media files, model tool-call logs, conversation state
    outbox             message payloads and phone numbers of this building's messages
    ticket_events      the resident's words, phone and photos inside the event data
    tickets            the reporter's free text (description, location) is replaced by the category
    units.notes, uploaded documents (protocols, land-registry extract, delivery proofs) and
    the debt letters / claim files (PDF, ZIP); audit_log entries of conversations (they quote
    residents) and every IP address of the building's entries

  kept for the accounting period (7 years in the plan; not deleted by this code)
    charges, payments, allocations, receipts (the PDF names the payer: a receipt is an
    accounting document), expenses and vendor invoices, bank lines (their bank description may
    name a payer), payment batches, monthly reports, the company's invoices, the management
    agreement and the assembly resolution, debt cases and actions as rows (stage, dates, sums)
"""
from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import handoff
from app.billing import common, recurring
from app.core import audit, auth, files, messaging, scheduler
from app.core.config import get_settings
from app.core.models import (
    AuditLog,
    Building,
    BuildingStatus,
    CommitteeMember,
    Conversation,
    DebtAction,
    DebtCase,
    Document,
    Lead,
    Message,
    Outbox,
    Person,
    Ticket,
    TicketEvent,
    Unit,
    UnitPerson,
    User,
    UserRole,
    Vendor,
)
from app.core.timeutil import ensure_utc, format_date, local_today, to_local, utcnow

log = logging.getLogger(__name__)
T_TERMINATION = "service_termination"
SCRUBBED = "[נמחק]"
# audit_log entities whose entries quote residents (messages, summaries of requests)
PERSONAL_AUDIT_ENTITIES = ("conversations", "agent", "persons", "messages")
EVENT_PERSONAL_KEYS = ("text", "reporter_phone", "matched", "media_paths", "media_path", "summary", "note", "file_path")


class LifecycleError(ValueError):
    pass


# ----------------------------------------------------------------------------
# Going live with a building (plan 4.1 steps 10-12)
# ----------------------------------------------------------------------------
T_WELCOME = "resident_welcome"
NO_LINK_YET = "יישלח עם בקשת התשלום הראשונה"


def _template_text(name: str, params: dict) -> str:
    """The approved wording of a template with its variables filled: what the resident reads."""
    import json
    import re
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "agent" / "templates" / "whatsapp_templates.json"
    for item in json.loads(path.read_text(encoding="utf-8"))["templates"]:
        if item["name"] == name:
            body = next(c["text"] for c in item["components"] if c["type"] == "BODY")
            return re.sub(r"\{\{(\w+)\}\}", lambda match: str(params.get(match.group(1), "")), body)
    raise LifecycleError(f"template {name} is not in whatsapp_templates.json")


def send_welcome(db: Session, building_id: int, *, only_person_ids: set[int] | None = None) -> int:
    """The first WhatsApp message to every resident (plan 4.1 step 10, 2.6): who we are, that the
    committee appointed us, that an automatic assistant answers, the short privacy notice with
    the link to the full one, how to write to us and how to pay. Once per person per building.
    `only_person_ids` (package 9): a person added from the screens after the building went live
    gets the message alone, without touching anybody else."""
    from app.billing import payments

    building = common.get_building(db, building_id)
    settings = get_settings()
    today = local_today()
    sent = 0
    links = db.execute(
        select(UnitPerson.person_id, UnitPerson.unit_id).join(Unit, Unit.id == UnitPerson.unit_id)
        .where(Unit.building_id == building_id, (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))
        .order_by(UnitPerson.is_payer.desc(), UnitPerson.id)).all()
    unit_of: dict[int, int] = {}
    for person_id, unit_id in links:
        unit_of.setdefault(person_id, unit_id)
    for person in building_people(db, building_id):
        if only_person_ids is not None and person.id not in only_person_ids:
            continue
        if not scheduler.claim_in_session(db, "welcome", f"welcome:{building_id}:{person.id}"):
            continue
        link = NO_LINK_YET
        unit_id = unit_of.get(person.id)
        if unit_id is not None and payments.unit_balance(db, unit_id) > 0:
            link = payments.payment_link(db, unit_id, allow_recurring=True).url
        params = {"brand_name": settings.BRAND_NAME, "building_address": building.address,
                  "privacy_notice_url": settings.PRIVACY_NOTICE_URL, "payment_link": link}
        messaging.send_template(db, person.phone_e164, T_WELCOME, {**params, "text": _template_text(T_WELCOME, params)},
                                building_id=building_id, essential=True)
        person.whatsapp_opt_in_at = person.whatsapp_opt_in_at or utcnow()
        sent += 1
    audit.record(db, action="welcome_sent", entity="buildings", entity_id=building_id, building_id=building_id,
                 after={"recipients": sent})
    return sent


def activate_building(db: Session, building_id: int, *, start_date=None, by_person_id: int | None = None) -> Building:
    """The building goes live (plan 4.1 step 12): status `active`, the first calendar month free
    (free_until = its last day), opening balances and the current month's charges created
    (docs/wp3-handoff.md, note 6), and the welcome message sent to every resident.
    Refused while the building has no committee member who may approve (plan obstacle 15)."""
    from app.billing import charges
    from app.core.timeutil import period_of

    building = common.get_building(db, building_id)
    if building.status not in (BuildingStatus.ONBOARDING, BuildingStatus.LEAD):
        raise LifecycleError(f"building {building_id} is {building.status.value}; only a building in onboarding is activated")
    if not common.committee_people(db, building_id, approvers=True):
        raise LifecycleError("the building has no committee member who may approve; it cannot go live (plan obstacle 15)")
    start = start_date or local_today()
    building.status, building.start_date = BuildingStatus.ACTIVE, start
    building.free_until = common.period_end(period_of(start))
    db.flush()
    charges.create_opening_balance_charges(db, building_id)
    if start <= local_today():
        charges.create_monthly_charges(db, building_id, period_of(local_today()))
    audit.record(db, action="building_activated", entity="buildings", entity_id=building_id, building_id=building_id,
                 actor_name=f"person:{by_person_id}" if by_person_id else None,
                 after={"start_date": start.isoformat(), "free_until": building.free_until.isoformat()})
    send_welcome(db, building_id)
    return building


# ----------------------------------------------------------------------------
# Offboarding (plan 4.8)
# ----------------------------------------------------------------------------
def building_people(db: Session, building_id: int) -> list[Person]:
    """Everybody of the building who has a phone: residents (owners, tenants) and committee."""
    today = local_today()
    people = list(db.scalars(
        select(Person).join(UnitPerson, UnitPerson.person_id == Person.id).join(Unit, Unit.id == UnitPerson.unit_id)
        .where(Unit.building_id == building_id, (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= today))
        .order_by(Person.id)))
    people += common.committee_people(db, building_id)
    unique = {p.id: p for p in people if p.phone_e164}
    return list(unique.values())


def give_notice(db: Session, building_id: int, *, by_person_id: int | None = None, now: datetime | None = None,
                next_contact: str = "נציגות הבניין") -> Building:
    """The committee announced it is leaving (4.8 step 1). Full service goes on until
    end_date; app.dispatch.triage already stops new commitments above the instant limit."""
    now = ensure_utc(now or utcnow())
    building = common.get_building(db, building_id)
    if building.status not in (BuildingStatus.ACTIVE, BuildingStatus.ONBOARDING):
        raise LifecycleError(f"building {building_id} is {building.status.value}; only an active building can give notice")
    building.status = BuildingStatus.OFFBOARDING
    building.offboarding_notice_at = now
    building.end_date = to_local(now).date() + timedelta(days=get_settings().OFFBOARDING_NOTICE_DAYS)
    db.flush()
    audit.record(db, action="offboarding_notice", entity="buildings", entity_id=building.id, building_id=building.id,
                 actor_name=f"person:{by_person_id}" if by_person_id else None,
                 after={"end_date": building.end_date.isoformat()})
    brand = get_settings().BRAND_NAME
    end = format_date(building.end_date)
    for person in building_people(db, building.id):
        text = (f"שלום {person.full_name},\nהשירות של {brand} בבניין ב{building.address} יסתיים ביום {end}.\n"
                f"עד אז הכול ממשיך כרגיל. מאותו יום פונים ומשלמים אל: {next_contact}.\n"
                "חיובים חודשיים קבועים בכרטיס אשראי יבוטלו באותו יום, ואין צורך לעשות דבר.\nתודה, ובהצלחה.\n"
                f"{brand}, בשם נציגות הבניין (הודעה אוטומטית)")
        messaging.send_template(db, person.phone_e164, T_TERMINATION,
                                {"recipient_name": person.full_name, "building_address": building.address,
                                 "end_date": end, "next_contact": next_contact, "text": text},
                                building_id=building.id, essential=True)
    handoff.alert_owner(db, "offboarding_notice",
                        f"הנציגות של {building.address} הודיעה על סיום ההתקשרות. יום השירות האחרון: {end}. "
                        "כדאי לתאם שיחה אחת עם הנציגות.", building_id=building.id,
                        dedupe_key=f"offboarding:{building.id}")
    return building


def close_building(db: Session, building_id: int, now: datetime | None = None) -> str:
    """The end date has come (4.8 steps 4-5): cancel the standing card charges, build the
    hand-over package, send it to the committee, mark the building closed. Returns the
    storage key of the ZIP."""
    from app.dashboard import reports

    now = ensure_utc(now or utcnow())
    building = common.get_building(db, building_id)
    if building.status != BuildingStatus.OFFBOARDING:
        raise LifecycleError(f"building {building_id} is {building.status.value}, not offboarding")
    cancelled = recurring.cancel_all_for_building(db, building.id)
    export = reports.build_export(db, building.id)
    key = files.get_storage().save(
        files.building_key(building.id, "export", f"mesira-{building.id}-{to_local(now):%Y%m%d}.zip"), export.zip_bytes)
    for person in common.committee_people(db, building.id):
        if person.phone_e164:
            messaging.send_document(db, person.phone_e164, key,
                                    "חבילת המסירה של הבניין: כל הנתונים והמסמכים בקבצים פתוחים. "
                                    "הקובץ כולל פרטים אישיים וחובות, נא לשמור אותו במקום בטוח.",
                                    building_id=building.id, essential=True)
    building.status = BuildingStatus.CLOSED
    building.closed_at = now
    if building.end_date is None:
        building.end_date = to_local(now).date()
    db.flush()
    audit.record(db, action="building_closed", entity="buildings", entity_id=building.id, building_id=building.id,
                 after={"end_date": building.end_date.isoformat(), "mandates_cancelled": cancelled,
                        "export_file": key, "export_items": len(export.filenames)})
    handoff.alert_owner(db, "building_closed",
                        f"הבניין {building.address} נסגר וחבילת המסירה נשלחה לנציגות. נשאר לך: לוותר על הרשאת הצפייה "
                        "בבנק ולסגור את חשבון הסליקה אחרי הזיכוי האחרון.", building_id=building.id,
                        dedupe_key=f"closed:{building.id}")
    return key


def close_due(db: Session, now: datetime | None = None) -> list[int]:
    now = ensure_utc(now or utcnow())
    today = to_local(now).date()
    closed = []
    for building in db.scalars(select(Building).where(Building.status == BuildingStatus.OFFBOARDING,
                                                      Building.end_date.is_not(None), Building.end_date <= today)):
        close_building(db, building.id, now)
        closed.append(building.id)
    return closed


# ----------------------------------------------------------------------------
# Anonymisation (plan 2.6, 4.8 step 7)
# ----------------------------------------------------------------------------
def _delete_file(key: str | None) -> None:
    if not key:
        return
    try:
        files.get_storage().delete(key)
    except Exception:  # noqa: BLE001 - a file that is already gone is fine
        log.warning("could not delete file %s", key)


def _people_to_anonymize(db: Session, building: Building) -> list[Person]:
    unit_people = set(db.scalars(select(UnitPerson.person_id).join(Unit, Unit.id == UnitPerson.unit_id)
                                 .where(Unit.building_id == building.id)))
    committee = set(db.scalars(select(CommitteeMember.person_id).where(CommitteeMember.building_id == building.id)))
    candidates = unit_people | committee
    if not candidates:
        return []
    # still tied to a building whose data must stay
    elsewhere = set(db.scalars(
        select(UnitPerson.person_id).join(Unit, Unit.id == UnitPerson.unit_id).join(Building, Building.id == Unit.building_id)
        .where(UnitPerson.person_id.in_(candidates), Building.id != building.id, Building.anonymized_at.is_(None))))
    elsewhere |= set(db.scalars(
        select(CommitteeMember.person_id).join(Building, Building.id == CommitteeMember.building_id)
        .where(CommitteeMember.person_id.in_(candidates), Building.id != building.id, Building.anonymized_at.is_(None))))
    admins = set(db.scalars(select(User.person_id).where(User.role == UserRole.ADMIN)))
    vendor_phones = set(db.scalars(select(Vendor.phone_e164).where(Vendor.phone_e164.is_not(None))))
    people = db.scalars(select(Person).where(Person.id.in_(candidates - elsewhere - admins)).order_by(Person.id)).all()
    return [p for p in people if p.phone_e164 is None or p.phone_e164 not in vendor_phones]


def anonymize_building(db: Session, building_id: int, now: datetime | None = None) -> dict:
    """Remove the personal data of a closed building; keep its accounting records.
    Safe to run twice. Returns counts (no personal data) that are also written to audit_log."""
    now = ensure_utc(now or utcnow())
    building = common.get_building(db, building_id)
    if building.status != BuildingStatus.CLOSED:
        raise LifecycleError(f"building {building_id} is {building.status.value}; only a closed building is anonymised")
    if building.anonymized_at is not None:
        return {"already": True}
    people = _people_to_anonymize(db, building)
    person_ids = {p.id for p in people}
    phones = {p.phone_e164 for p in people if p.phone_e164}
    counts = {"persons": len(people), "messages": 0, "outbox": 0, "ticket_events": 0, "documents": 0, "files": 0,
              "audit_entries": 0}

    # conversations and their messages
    conversations = db.scalars(select(Conversation).where(
        (Conversation.building_id == building.id) | (Conversation.person_id.in_(person_ids or {0}))
        | (Conversation.phone_e164.in_(phones or {""})))).all()
    conversation_ids = [c.id for c in conversations]
    for message in db.scalars(select(Message).where(Message.conversation_id.in_(conversation_ids or [0]))):
        if message.media_path:
            _delete_file(message.media_path)
            counts["files"] += 1
        message.body, message.media_path, message.llm_tool_calls_json = SCRUBBED, None, None
        counts["messages"] += 1
    for conversation in conversations:
        conversation.state_json, conversation.phone_e164 = {}, None

    # the outgoing queue: payloads carry names, sums and phone numbers
    for row in db.scalars(select(Outbox).where((Outbox.building_id == building.id) | (Outbox.to_phone.in_(phones or {""})))):
        template = (row.payload_json or {}).get("template")
        row.payload_json = {"scrubbed": True, **({"template": template} if template else {})}
        row.to_phone = "anonymized"
        counts["outbox"] += 1

    # tickets: the reporter's own words and photos
    from app.agent import texts as agent_texts

    for ticket in db.scalars(select(Ticket).where(Ticket.building_id == building.id)):
        label = agent_texts.CATEGORY_HE.get(str(getattr(ticket.category, "value", ticket.category)), "תקלה")
        ticket.description, ticket.location = f"קריאה בנושא {label} ({SCRUBBED})", None
        for event in db.scalars(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id)):
            data = event.data_json
            if not isinstance(data, dict) or not any(key in data for key in EVENT_PERSONAL_KEYS):
                continue
            for path in list(data.get("media_paths") or []) + [data.get("media_path")]:
                if path:
                    _delete_file(path)
                    counts["files"] += 1
            # an invoice file stays: it is the voucher of an expense
            event.data_json = {k: v for k, v in data.items()
                               if k not in EVENT_PERSONAL_KEYS or (k == "file_path" and event.type == "invoice_received")}
            counts["ticket_events"] += 1

    # uploaded documents, debt letters and claim files
    for document in db.scalars(select(Document).where(Document.building_id == building.id)):
        if (document.notes or "") == "generated":           # reports the system produced: accounting
            continue
        _delete_file(document.file_path)
        db.delete(document)
        counts["documents"] += 1
        counts["files"] += 1
    for action in db.scalars(select(DebtAction).join(DebtCase, DebtCase.id == DebtAction.debt_case_id)
                             .where(DebtCase.building_id == building.id)):
        if action.document_file_path:
            _delete_file(action.document_file_path)
            action.document_file_path = None
            counts["files"] += 1
        action.delivery_proof = None
    for unit in db.scalars(select(Unit).where(Unit.building_id == building.id)):
        unit.notes = None

    # people and their logins
    for person in people:
        user = db.scalar(select(User).where(User.person_id == person.id))
        if user is not None and user.active:
            auth.set_user_active(db, user.id, False)
        person.full_name, person.phone_e164, person.email = f"דייר לשעבר {person.id}", None, None
        person.whatsapp_opt_in_at, person.verified = None, False

    # the audit trail: entries that quote residents, and every IP address
    for entry in db.scalars(select(AuditLog).where(AuditLog.building_id == building.id)):
        if entry.entity in PERSONAL_AUDIT_ENTITIES:
            entry.before_json, entry.after_json = None, {"scrubbed": True}
            counts["audit_entries"] += 1
        entry.ip = None

    building.anonymized_at = now
    db.flush()
    audit.record(db, action="building_anonymized", entity="buildings", entity_id=building.id, building_id=building.id,
                 after=counts)
    return counts


def anonymize_due(db: Session, now: datetime | None = None) -> list[int]:
    now = ensure_utc(now or utcnow())
    cutoff = to_local(now).date() - timedelta(days=get_settings().ANONYMIZE_AFTER_DAYS)
    done = []
    for building in db.scalars(select(Building).where(Building.status == BuildingStatus.CLOSED,
                                                      Building.anonymized_at.is_(None),
                                                      Building.end_date.is_not(None), Building.end_date <= cutoff)):
        anonymize_building(db, building.id, now)
        done.append(building.id)
    return done


# ----------------------------------------------------------------------------
# Leads (07-sales/landing/privacy.html)
# ----------------------------------------------------------------------------
def purge_expired_leads(db: Session, now: datetime | None = None) -> int:
    """Delete leads (row and quote PDF) older than LEAD_RETENTION_MONTHS. A lead whose building
    joined is deleted as well: the building's own records hold what is needed from then on."""
    now = ensure_utc(now or utcnow())
    months = get_settings().LEAD_RETENTION_MONTHS
    cutoff = now - timedelta(days=round(months * 30.4375))
    leads = db.scalars(select(Lead).where(Lead.created_at < cutoff)).all()
    for lead in leads:
        _delete_file(lead.quote_pdf_path)
        for entry in db.scalars(select(AuditLog).where(AuditLog.entity == "leads", AuditLog.entity_id == lead.id)):
            entry.ip = None
        db.delete(lead)
    if leads:
        db.flush()
        audit.record(db, action="leads_purged", entity="leads", after={"deleted": len(leads), "older_than_months": months})
    return len(leads)


def delete_lead(db: Session, lead_id: int, *, by: str = "owner") -> bool:
    """A lead asked to be deleted (privacy.html: "או מוקדם יותר אם תבקשו")."""
    lead = db.get(Lead, lead_id)
    if lead is None:
        return False
    _delete_file(lead.quote_pdf_path)
    for entry in db.scalars(select(AuditLog).where(AuditLog.entity == "leads", AuditLog.entity_id == lead.id)):
        entry.ip = None
    db.delete(lead)
    db.flush()
    audit.record(db, action="lead_deleted", entity="leads", entity_id=lead_id, after={"by": by})
    return True


# ----------------------------------------------------------------------------
# Scheduled jobs
# ----------------------------------------------------------------------------
@scheduler.job("anonymize_closed_buildings")
def anonymize_closed_buildings(db: Session, now: datetime) -> dict:
    return {"closed": close_due(db, now), "anonymized": anonymize_due(db, now)}


@scheduler.job("purge_expired_leads")
def purge_expired_leads_job(db: Session, now: datetime) -> int:
    return purge_expired_leads(db, now)


# ----------------------------------------------------------------------------
# Command line (the same actions as the screens of package 9)
# ----------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    from app.core import db as core_db

    parser = argparse.ArgumentParser(description="End-of-service actions for one building, or delete one lead.")
    parser.add_argument("action", choices=["activate", "notice", "close", "anonymize", "delete-lead"])
    parser.add_argument("id", type=int, help="building id (or lead id for delete-lead)")
    parser.add_argument("--next-contact", default="נציגות הבניין", help="who residents turn to after the end date")
    parser.add_argument("--start", help="activate: the first day of service, YYYY-MM-DD (default: today)")
    args = parser.parse_args(argv)
    with core_db.session_scope() as session, audit.actor("owner:cli"):
        if args.action == "activate":
            from datetime import date as _date

            building = activate_building(session, args.id, start_date=_date.fromisoformat(args.start) if args.start else None)
            print(f"building {building.id} is active from {building.start_date}; free until {building.free_until}; "
                  "the welcome message went out to the residents")
        elif args.action == "notice":
            building = give_notice(session, args.id, next_contact=args.next_contact)
            print(f"notice recorded; last day of service: {building.end_date}")
        elif args.action == "close":
            print("closed; hand-over package:", close_building(session, args.id))
        elif args.action == "anonymize":
            print(anonymize_building(session, args.id))
        else:
            print("deleted" if delete_lead(session, args.id) else "no such lead")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
