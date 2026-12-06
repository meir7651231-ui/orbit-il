"""The debt ladder, payment plans and the claim file (plan 4.6).

Days are counted from the 1st of the month of the oldest unpaid charge:

    day 10  reminder1        friendly WhatsApp reminder with a payment link
    day 20  reminder2        second reminder, offers a standing monthly charge
    day 30  notice           formal arrears notice (WhatsApp + PDF), also to the owner
                             when the payer is a tenant
    day 45  personal         the unit enters the committee's "debtors to handle" list;
                             a committee member (or the owner of the company) calls
    day 60  warning_letter   letter before a claim, to the OWNER only. The system only
                             PREPARES it; it is sent only after a committee member
                             approves that specific letter (approve_warning_letter)
    day 75  claim_ready      the claim file (ZIP) for the Supervisor of Land
                             Registration, at least 14 days after the letter was sent.
                             The committee alone decides whether to file.

Rules that are enforced here, not left to wording:
- full payment of the overdue debt closes the case at once (on_payment) and at the
  latest on the next daily run;
- an approved payment plan freezes the ladder; a broken plan unfreezes it;
- the warning letter is never sent without approved_by_person_id of a committee member
  of the same building who may approve;
- an approved warning letter that did not reach the owner (the send failed, it is still
  queued, WhatsApp reported it undelivered, the owner has no phone) does not carry the
  case to claim_ready: the case waits at the letter until the letter leaves or the
  committee uploads a registered-mail delivery proof (letter_delivery, letter_hold);
- only amounts on the unit statement are demanded; interest rows appear only when the
  building has a recorded basis (buildings.late_interest_basis);
- messages go to the payer and the owner personally, never to a group; nothing is
  published, no service is cut, nobody else is contacted.

The texts come from 01-legal/debt-letters.md (package 1) unchanged; the "draft for
lawyer review" mark of the template is printed on every PDF until the lawyer removes it
from the template.

State kept on debt_cases: stage = the last stage performed, stage_due_at = when the
next one is due, opened_at = the day-10 moment (so the day count is opened_at - 10 days),
total_agorot = the overdue debt, frozen_until = end of a payment plan.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import common, notify, payments
from app.billing.common import BillingError, ils
from app.core import audit, documents, files
from app.core.models import (
    Building,
    Charge,
    ChargeType,
    DebtAction,
    DebtCase,
    DebtStage,
    Document,
    DocumentType,
    Outbox,
    OutboxStatus,
    Payment,
    PaymentPlan,
    Person,
    Unit,
)
from app.core.timeutil import ensure_utc, format_date, format_period, local_to_utc, to_local, utcnow

log = logging.getLogger(__name__)

STAGE_DAYS: dict[DebtStage, int] = {
    DebtStage.REMINDER1: 10, DebtStage.REMINDER2: 20, DebtStage.NOTICE: 30,
    DebtStage.PERSONAL: 45, DebtStage.WARNING_LETTER: 60, DebtStage.CLAIM_READY: 75,
}
LADDER = list(STAGE_DAYS)
WARNING_LETTER_DAYS_TO_PAY = 14
# A letter approved on a Friday evening leaves on Sunday morning (the sending window). Up to
# this many days between the approval and the real sending, the date printed in the letter
# stands; a letter that left later gives the owner the full days to pay from the day it left.
LATE_SEND_SLACK_DAYS = 2
DELIVERED_RECEIPTS = {"delivered", "read"}          # outbox.delivery_status values from the provider
FAILED_RECEIPTS = {"failed", "undelivered", "undeliverable"}
TEMPLATE = "debt-letters"
PLAN_ACTIVE, PLAN_BROKEN, PLAN_COMPLETED, PLAN_CANCELLED = "active", "broken", "completed", "cancelled"


# ----------------------------------------------------------------------------
# What is owed
# ----------------------------------------------------------------------------
@dataclass
class DebtItem:
    charge: Charge
    paid_agorot: int
    balance_agorot: int


def anchor_date(charge: Charge) -> date:
    """The day from which a charge's ladder days are counted: the 1st of its month
    (for a debt carried over from before we started: the day it was loaded)."""
    if charge.type == ChargeType.OPENING_BALANCE and charge.due_date is not None:
        return charge.due_date
    return common.period_start(charge.period)


def overdue_items(db: Session, unit_id: int, today: date) -> list[DebtItem]:
    """Open charges whose due date has passed, oldest first. Interest charges count only
    when the building has a recorded basis for them."""
    unit = common.get_unit(db, unit_id)
    building = db.get(Building, unit.building_id)
    has_basis = bool((building.late_interest_basis or "").strip())
    items = []
    for charge in payments.open_charges(db, unit_id):
        if charge.type == ChargeType.INTEREST and not has_basis:
            continue
        if (charge.due_date or anchor_date(charge)) > today:
            continue
        paid = payments.charge_paid(db, charge.id)
        if charge.amount_agorot - paid > 0:
            items.append(DebtItem(charge=charge, paid_agorot=paid, balance_agorot=charge.amount_agorot - paid))
    return items


def overdue_total(db: Session, unit_id: int, today: date) -> int:
    return sum(item.balance_agorot for item in overdue_items(db, unit_id, today))


def debt_table_markdown(items: list[DebtItem]) -> str:
    """The {{debt_table}} of the letters, limited to charges that are already due."""
    rows = []
    for item in items:
        charge = item.charge
        period = format_period(charge.period) if common.PERIOD_RE.match(charge.period or "") else (charge.period or "")
        rows.append([period, documents.CHARGE_TYPE_HE.get(charge.type.value, charge.type.value),
                     documents.format_ils(charge.amount_agorot), documents.format_ils(item.paid_agorot),
                     documents.format_ils(item.balance_agorot)])
    total = sum(item.balance_agorot for item in items)
    rows.append(["**סך הכול**", "", "", "", f"**{documents.format_ils(total)}**"])
    return documents.md_table(["חודש", "סוג החיוב", "סכום החיוב (₪)", "שולם על החשבון (₪)", "יתרה לתשלום (₪)"], rows)


# ----------------------------------------------------------------------------
# Cases
# ----------------------------------------------------------------------------
def open_case(db: Session, unit_id: int) -> DebtCase | None:
    return db.scalars(select(DebtCase).where(DebtCase.unit_id == unit_id, DebtCase.stage != DebtStage.CLOSED)
                      .order_by(DebtCase.id.desc())).first()


def open_cases(db: Session, building_id: int) -> list[DebtCase]:
    """The committee's debtor list (plan 2.6: visible to the committee only)."""
    return list(db.scalars(select(DebtCase).where(DebtCase.building_id == building_id,
                                                  DebtCase.stage != DebtStage.CLOSED).order_by(DebtCase.id)))


def case_actions(db: Session, case_id: int) -> list[DebtAction]:
    return list(db.scalars(select(DebtAction).where(DebtAction.debt_case_id == case_id).order_by(DebtAction.at, DebtAction.id)))


def last_action(db: Session, case_id: int, stage: DebtStage) -> DebtAction | None:
    return db.scalars(select(DebtAction).where(DebtAction.debt_case_id == case_id, DebtAction.stage == stage)
                      .order_by(DebtAction.id.desc())).first()


def active_plan(db: Session, case_id: int) -> PaymentPlan | None:
    return db.scalars(select(PaymentPlan).where(PaymentPlan.debt_case_id == case_id, PaymentPlan.status == PLAN_ACTIVE)
                      .order_by(PaymentPlan.id.desc())).first()


def close_case(db: Session, case: DebtCase, reason: str) -> DebtCase:
    if case.stage == DebtStage.CLOSED:
        return case
    case.stage = DebtStage.CLOSED
    case.closed_reason = reason[:200]
    case.stage_due_at = None
    case.frozen_until = None
    plan = active_plan(db, case.id)
    if plan is not None:
        plan.status = PLAN_COMPLETED if reason == "paid" else PLAN_CANCELLED
    db.flush()
    return case


def on_payment(db: Session, unit_id: int) -> None:
    """Called after every payment: full payment of the overdue debt stops the ladder.
    While a payment plan is active the case stays open (and frozen) until the plan ends,
    unless the unit has paid everything it was charged."""
    case = open_case(db, unit_id)
    if case is None:
        return
    total = overdue_total(db, unit_id, to_local(utcnow()).date())
    if active_plan(db, case.id) is not None:
        if payments.unit_balance(db, unit_id) <= 0:
            case.total_agorot = 0
            close_case(db, case, "paid")
        elif case.total_agorot != total:
            case.total_agorot = total
            db.flush()
        return
    if total <= 0:
        case.total_agorot = 0
        close_case(db, case, "paid")
    elif case.total_agorot != total:
        case.total_agorot = total
        db.flush()


def _next_due(case: DebtCase, performed: DebtStage, on: date) -> datetime | None:
    index = LADDER.index(performed)
    if index + 1 >= len(LADDER):
        return None
    following = LADDER[index + 1]
    anchor = to_local(case.opened_at).date() - timedelta(days=STAGE_DAYS[DebtStage.REMINDER1])
    due = max(anchor + timedelta(days=STAGE_DAYS[following]),
              on + timedelta(days=STAGE_DAYS[following] - STAGE_DAYS[performed]))
    return local_to_utc(due, time(0, 0))


# ----------------------------------------------------------------------------
# Letters
# ----------------------------------------------------------------------------
def draft_mark(template: str = TEMPLATE) -> str | None:
    """The "draft for lawyer review" line of a package 1 template, as written there."""
    preamble = documents.split_sections(documents.load_template(template))[0][1]
    match = re.search(r"\*\*טיוטה[^*\n]*\*\*", preamble)
    return match.group(0) if match else None


def _save(building_id: int, name: str, data: bytes) -> str:
    return files.get_storage().save(files.building_key(building_id, "debt", name), data)


def _letter_pdf(db: Session, case: DebtCase, action: DebtAction, section: str, items: list[DebtItem],
                link_url: str, recipient: str) -> bytes:
    text, _missing = documents.render_markdown(
        db, TEMPLATE, case.building_id, section=section, strict=True, unit_id=case.unit_id, debt_case_id=case.id,
        debt_action_id=action.id, recipient=recipient,
        extra={"payment_link": link_url, "debt_table": debt_table_markdown(items)})
    mark = draft_mark()
    if mark:
        text = f"{mark}\n\n{text}"
    title = re.search(r"^#{1,3}\s+(.+)$", text, re.M)
    return documents.markdown_to_pdf(text, title=title.group(1) if title else section)


def _whatsapp(db: Session, case: DebtCase, section: str, link_url: str, person: Person, *,
              charge: Charge | None = None, charge_balance: int | None = None) -> str:
    extra = {"payment_link": link_url, "recipient_name": person.full_name, "owner_name": person.full_name}
    if charge_balance is not None:
        extra["charge_amount"] = documents.format_ils(charge_balance)
    return documents.render_whatsapp(db, TEMPLATE, case.building_id, section=section, strict=True, unit_id=case.unit_id,
                                     charge_id=charge.id if charge else None, debt_case_id=case.id, extra=extra)


def _params(case: DebtCase, unit: Unit, person: Person, link_url: str) -> dict:
    return {"recipient_name": person.full_name, "unit_number": unit.number, "debt_total": ils(case.total_agorot),
            "payment_link": link_url, "debt_case_id": case.id}


def _link(db: Session, case: DebtCase) -> str:
    return payments.payment_link(db, case.unit_id, amount_agorot=case.total_agorot, allow_recurring=True).url


# ----------------------------------------------------------------------------
# The stages
# ----------------------------------------------------------------------------
def _stage_reminder(db: Session, case: DebtCase, stage: DebtStage, items: list[DebtItem], now: datetime) -> DebtAction:
    unit = db.get(Unit, case.unit_id)
    link = _link(db, case)
    oldest = items[0]
    template = notify.T_REMINDER_1 if stage == DebtStage.REMINDER1 else notify.T_REMINDER_2
    recipients = common.payers_of(db, unit.id)
    texts = [(person, _whatsapp(db, case, stage.value, link, person, charge=oldest.charge,
                                charge_balance=oldest.balance_agorot)) for person in recipients]
    action = DebtAction(debt_case_id=case.id, stage=stage, at=now)
    db.add(action)
    db.flush()
    charge_params = {"charge_amount": ils(oldest.balance_agorot), "charge_period": format_period(oldest.charge.period)}
    rows = [notify.send(db, person, template, text, {**_params(case, unit, person, link), **charge_params},
                        building_id=case.building_id) for person, text in texts]
    if texts:
        stamp = to_local(now).strftime("%Y%m%d")
        action.document_file_path = _save(case.building_id, f"case-{case.id}-{stage.value}-{stamp}.txt",
                                          texts[0][1].encode("utf-8"))
    action.delivery_proof = notify.proof(rows) or "undeliverable:no_phone"
    return action


def _stage_notice(db: Session, case: DebtCase, items: list[DebtItem], now: datetime) -> DebtAction:
    unit = db.get(Unit, case.unit_id)
    link = _link(db, case)
    action = DebtAction(debt_case_id=case.id, stage=DebtStage.NOTICE, at=now)
    db.add(action)
    db.flush()
    pdf = _letter_pdf(db, case, action, "notice", items, link, "payer")
    recipients = common.payers_of(db, unit.id)
    for owner in common.owners_of(db, unit.id):            # the owner too when the payer is a tenant
        if owner.id not in {p.id for p in recipients}:
            recipients.append(owner)
    texts = [(person, _whatsapp(db, case, "notice", link, person)) for person in recipients]
    action.document_file_path = _save(case.building_id, f"case-{case.id}-notice-{to_local(now):%Y%m%d}.pdf", pdf)
    rows = []
    for person, text in texts:
        rows.append(notify.send(db, person, notify.T_NOTICE, text, _params(case, unit, person, link),
                                building_id=case.building_id))
        notify.send_file(db, person, action.document_file_path, "הודעה על פיגור בתשלומים", building_id=case.building_id)
    action.delivery_proof = notify.proof(rows) or "undeliverable:no_phone"
    return action


def _stage_personal(db: Session, case: DebtCase, now: datetime) -> DebtAction:
    unit = db.get(Unit, case.unit_id)
    building = db.get(Building, case.building_id)
    payer_names = ", ".join(p.full_name for p in common.payers_of(db, unit.id))
    action = DebtAction(debt_case_id=case.id, stage=DebtStage.PERSONAL, at=now)
    db.add(action)
    db.flush()
    text = (f"שלום, דירה {unit.number} ב{building.address} בפיגור של {ils(case.total_agorot)} ₪ כבר יותר מ-45 יום, "
            f"אחרי שתי תזכורות והודעת פיגור רשמית.\n"
            f"בשלב הזה מומלצת שיחה אישית של חבר נציגות עם {payer_names or 'בעל הדירה'}. "
            f"אפשר להציע הסדר תשלומים; ההסדר נרשם אחרי אישור חבר נציגות בלוח הבקרה.\n"
            f"הדירה מופיעה ברשימת \"חייבים לטיפול\" בלוח הבקרה. המידע מיועד לחברי הנציגות בלבד.\n{notify.signature()}")
    params = {"unit_number": unit.number, "debt_total": ils(case.total_agorot), "debt_case_id": case.id,
              "update_text": f"פיגור של {ils(case.total_agorot)} ₪ יותר מ-45 יום; מומלצת שיחה אישית של חבר נציגות"}
    rows = notify.send_committee(db, case.building_id, notify.T_COMMITTEE_DEBT, text, params)
    for admin in common.admin_people(db):
        rows.append(notify.send(db, admin, notify.T_COMMITTEE_DEBT, text, params, building_id=case.building_id))
    action.delivery_proof = "committee_list;" + (notify.proof(rows) or "")
    return action


def _stage_prepare_warning_letter(db: Session, case: DebtCase, items: list[DebtItem], now: datetime) -> DebtAction:
    """Day 60: prepare the letter and ask the committee to approve it. Nothing is sent
    to the owner here."""
    unit = db.get(Unit, case.unit_id)
    link = _link(db, case)
    action = DebtAction(debt_case_id=case.id, stage=DebtStage.WARNING_LETTER, at=now, approved_by_person_id=None)
    db.add(action)
    db.flush()
    pdf = _letter_pdf(db, case, action, "warning_letter", items, link, "owner")
    action.document_file_path = _save(case.building_id, f"case-{case.id}-warning-letter-draft-{to_local(now):%Y%m%d}.pdf", pdf)
    text = (f"שלום, מכתב התראה לפני תביעה לבעל/ת דירה {unit.number} (חוב של {ils(case.total_agorot)} ₪) מוכן ומצורף.\n"
            f"המכתב לא יישלח בלי אישור של חבר נציגות. לאישור או לדחייה: לוח הבקרה, \"חייבים לטיפול\".\n"
            f"{notify.signature()}")
    notify.send_committee(db, case.building_id, notify.T_COMMITTEE_APPROVE_LETTER, text,
                          {"unit_number": unit.number, "debt_total": ils(case.total_agorot),
                           "debt_case_id": case.id, "debt_action_id": action.id,
                           "update_text": f"המכתב מוכן (חוב של {ils(case.total_agorot)} ₪) וממתין לאישור"},
                          file_path=action.document_file_path)
    action.delivery_proof = None            # filled when the letter is really sent
    return action


def approve_warning_letter(db: Session, debt_action_id: int, approved_by_person_id: int,
                           now: datetime | None = None) -> DebtAction:
    """A committee member approves one specific warning letter; only then is it dated,
    produced in its final form and sent to the owner(s) of the unit. The 14 days to pay
    run from this moment. The committee also gets the PDF to send by registered mail."""
    action = db.get(DebtAction, debt_action_id)
    if action is None or action.stage != DebtStage.WARNING_LETTER:
        raise BillingError("warning letter not found")
    case = db.get(DebtCase, action.debt_case_id)
    if not common.is_committee_approver(db, case.building_id, approved_by_person_id):
        raise BillingError("only a committee member of this building who may approve can approve a warning letter")
    if _is_party(db, case.unit_id, approved_by_person_id):
        raise BillingError("a committee member cannot approve a letter about their own unit")
    if action.approved_by_person_id is not None:
        return action
    if case.stage != DebtStage.WARNING_LETTER or last_action(db, case.id, DebtStage.WARNING_LETTER).id != action.id:
        raise BillingError("this letter is no longer the current step of the case")
    if active_plan(db, case.id) is not None:
        raise BillingError("the case has an active payment plan")
    now = ensure_utc(now) if now else utcnow()
    today = to_local(now).date()
    items = overdue_items(db, case.unit_id, today)
    total = sum(i.balance_agorot for i in items)
    if total <= 0:
        case.total_agorot = 0
        close_case(db, case, "paid")
        raise BillingError("the debt was paid; the case is closed")
    case.total_agorot = total
    unit = db.get(Unit, case.unit_id)
    owners = common.owners_of(db, unit.id)
    if not owners:
        raise BillingError("the unit has no registered owner to address the letter to")
    link = _link(db, case)
    action.approved_by_person_id = approved_by_person_id
    action.at = now
    db.flush()
    pdf = _letter_pdf(db, case, action, "warning_letter", items, link, "owner")
    texts = [(owner, _whatsapp(db, case, "warning_letter", link, owner)) for owner in owners]
    action.document_file_path = _save(case.building_id, f"case-{case.id}-warning-letter-{today:%Y%m%d}.pdf", pdf)
    rows = []
    for owner, text in texts:
        rows.append(notify.send(db, owner, notify.T_WARNING_LETTER, text,
                                {**_params(case, unit, owner, link), "owner_name": owner.full_name,
                                 "pay_by_date": format_date(today + timedelta(days=WARNING_LETTER_DAYS_TO_PAY))},
                                building_id=case.building_id))
        notify.send_file(db, owner, action.document_file_path, "מכתב התראה", building_id=case.building_id)
    action.delivery_proof = notify.proof(rows) or "undeliverable:no_phone"
    pay_by = today + timedelta(days=WARNING_LETTER_DAYS_TO_PAY)
    earliest_claim = local_to_utc(pay_by + timedelta(days=1), time(0, 0))
    if case.stage_due_at is None or case.stage_due_at < earliest_claim:
        case.stage_due_at = earliest_claim
    audit.record(db, action="warning_letter_approved", entity="debt_cases", entity_id=case.id,
                 building_id=case.building_id, actor_name=f"person:{approved_by_person_id}",
                 after={"debt_action_id": action.id, "total_agorot": total, "pay_by": pay_by.isoformat()})
    delivery = letter_delivery(db, case, action)        # the committee is told what really happened
    if delivery.delivered:
        happened = "אושר ונשלח בוואטסאפ"
    elif delivery.state == QUEUED:
        happened = "אושר, וממתין בתור לשליחה בוואטסאפ"
    else:
        happened = f"אושר אבל לא נשלח: {HOLD_HE[delivery.state]}"
    text = (f"שלום, מכתב ההתראה לבעל/ת דירה {unit.number} {happened}. המכתב מצורף.\n"
            f"נבקש לשלוח אותו גם בדואר רשום לכתובת הדירה, ולהעלות את אישור המשלוח ללוח הבקרה. "
            f"המועד לתשלום לפי המכתב: {format_date(pay_by)}.\n{notify.signature()}")
    notify.send_committee(db, case.building_id, notify.T_COMMITTEE_APPROVE_LETTER, text,
                          {"unit_number": unit.number, "debt_case_id": case.id, "debt_action_id": action.id,
                           "pay_by_date": format_date(pay_by),
                           "update_text": f"המכתב {happened}; נא לשלוח אותו גם בדואר רשום. המועד לתשלום {format_date(pay_by)}"},
                          file_path=action.document_file_path)
    db.flush()
    return action


# ----------------------------------------------------------------------------
# Did the warning letter reach the owner?
# ----------------------------------------------------------------------------
SENT, CONFIRMED, REGISTERED, RECORDED = "sent", "confirmed", "registered", "recorded"
QUEUED, FAILED, REJECTED, NO_PHONE = "queued", "failed", "rejected", "no_phone"
HOLD_HE = {QUEUED: "המכתב עדיין ממתין בתור לשליחה", FAILED: "שליחת המכתב בוואטסאפ נכשלה",
           REJECTED: "וואטסאפ דיווח שהמכתב לא נמסר לבעל הדירה", NO_PHONE: "לבעל הדירה אין מספר טלפון רשום"}


@dataclass
class LetterDelivery:
    """What the records say about one approved warning letter.

    state: sent        handed to WhatsApp, and no failure was reported
           confirmed   WhatsApp reported it delivered or read
           registered  the committee uploaded a registered-mail delivery proof for the case
           recorded    an older proof that names no outbox rows (kept as delivered)
           queued      still waiting in the outbox (sending window, or a retry)
           failed      the send failed (or the message was suppressed)
           rejected    it was sent, and WhatsApp then reported that it was not delivered
           no_phone    no owner has a phone number, so nothing was sent
    """
    state: str
    left_on: date | None = None             # local day the WhatsApp message really left
    not_before: datetime | None = None      # queued: the outbox will not send before this
    error: str | None = None                # the provider's last error, as recorded

    @property
    def delivered(self) -> bool:
        return self.state in (SENT, CONFIRMED, REGISTERED, RECORDED)


def proof_outbox_rows(db: Session, proof: str | None) -> list[Outbox]:
    """The outbox rows a debt_actions.delivery_proof names (see notify.proof)."""
    listed = re.search(r"whatsapp:outbox:([\d,]+)", proof or "")
    ids = [int(part) for part in listed.group(1).split(",") if part] if listed else []
    return list(db.scalars(select(Outbox).where(Outbox.id.in_(ids)).order_by(Outbox.id))) if ids else []


def delivery_proofs(db: Session, case: DebtCase, since: datetime | None = None) -> list[Document]:
    """Registered-mail delivery proofs the committee uploaded for this case: attached to
    the case itself, or to its unit since `since` (default: since the case was opened; the
    documents page of the dashboard attaches an upload to a unit, not to a case)."""
    since = ensure_utc(since or case.opened_at)
    rows = db.scalars(select(Document).where(Document.building_id == case.building_id,
                                             Document.doc_type == DocumentType.DELIVERY_PROOF)
                      .order_by(Document.uploaded_at, Document.id))
    return [d for d in rows if d.debt_case_id == case.id
            or (d.debt_case_id is None and d.unit_id == case.unit_id and ensure_utc(d.uploaded_at) >= since)]


def letter_delivery(db: Session, case: DebtCase, letter: DebtAction) -> LetterDelivery:
    """Whether an approved warning letter reached at least one owner: from the outbox rows
    its delivery_proof names (their status, and the provider's delivery_status when one
    came in), and from registered-mail proofs uploaded after the approval."""
    rows = proof_outbox_rows(db, letter.delivery_proof)
    left = [r for r in rows if r.status == OutboxStatus.SENT and (r.delivery_status or "") not in FAILED_RECEIPTS]
    if left:
        days = [to_local(r.sent_at).date() for r in left if r.sent_at is not None]
        confirmed = any((r.delivery_status or "") in DELIVERED_RECEIPTS for r in left)
        return LetterDelivery(CONFIRMED if confirmed else SENT, left_on=min(days) if days else None)
    if delivery_proofs(db, case, since=letter.at):
        return LetterDelivery(REGISTERED)
    queued = [r for r in rows if r.status == OutboxStatus.QUEUED]
    if queued:
        waits = [r.not_before for r in queued if r.not_before is not None]
        errors = [r.last_error for r in queued if r.last_error]
        return LetterDelivery(QUEUED, not_before=min(waits) if waits else None, error=errors[-1] if errors else None)
    if any(r.status == OutboxStatus.SENT for r in rows):
        return LetterDelivery(REJECTED)
    if rows:
        errors = [r.last_error for r in rows if r.last_error]
        return LetterDelivery(FAILED, error=errors[-1] if errors else None)
    if (letter.delivery_proof or "").startswith("undeliverable"):
        return LetterDelivery(NO_PHONE)
    return LetterDelivery(RECORDED)


def letter_hold(db: Session, case: DebtCase) -> LetterDelivery | None:
    """The delivery state of the case's approved warning letter while it holds the case at
    the letter stage; None when nothing holds it (the case is not at the letter, the letter
    is not approved yet, or it left)."""
    if case.stage != DebtStage.WARNING_LETTER:
        return None
    letter = last_action(db, case.id, DebtStage.WARNING_LETTER)
    if letter is None or letter.approved_by_person_id is None:
        return None
    delivery = letter_delivery(db, case, letter)
    return None if delivery.delivered else delivery


def claim_wait_from(letter: DebtAction, delivery: LetterDelivery) -> date:
    """The day the owner's days to pay are counted from: the approval day printed in the
    letter, or the day the letter really left when that is later than the sending window
    explains."""
    approved_on = to_local(letter.at).date()
    if delivery.left_on is not None and delivery.left_on > approved_on + timedelta(days=LATE_SEND_SLACK_DAYS):
        return delivery.left_on
    return approved_on


def _note_held_letter(db: Session, case: DebtCase, letter: DebtAction, delivery: LetterDelivery) -> None:
    """Tell the committee, once per letter, that the case waits because the letter did not
    reach the owner."""
    already = db.scalar(select(func.count()).select_from(audit.AuditLog).where(
        audit.AuditLog.action == "warning_letter_undelivered", audit.AuditLog.entity == "debt_actions",
        audit.AuditLog.entity_id == letter.id))
    if already:
        return
    unit = db.get(Unit, case.unit_id)
    audit.record(db, action="warning_letter_undelivered", entity="debt_actions", entity_id=letter.id,
                 building_id=case.building_id, after={"debt_case_id": case.id, "state": delivery.state,
                                                      "error": (delivery.error or "")[:300]})
    reason = HOLD_HE[delivery.state]
    text = (f"שלום, מכתב ההתראה לבעל/ת דירה {unit.number} אושר אבל לא הגיע ליעדו: {reason}.\n"
            f"הטיפול בחוב לא יתקדם לריכוז מסמכים לתביעה עד שהמכתב יימסר. "
            f"אפשר לשלוח אותו בדואר רשום ולהעלות את אישור המסירה בלוח הבקרה, בדף המסמכים.\n{notify.signature()}")
    notify.send_committee(db, case.building_id, notify.T_COMMITTEE_DEBT, text,
                          {"unit_number": unit.number, "debt_case_id": case.id, "debt_total": ils(case.total_agorot),
                           "update_text": f"מכתב ההתראה לא נמסר ({reason}); הטיפול ממתין עד למסירה"})


def _stage_claim_ready(db: Session, case: DebtCase, now: datetime) -> DebtAction:
    from app.billing import claim_file

    unit = db.get(Unit, case.unit_id)
    built = claim_file.build_claim_file(db, case.id, now=now)
    action = DebtAction(debt_case_id=case.id, stage=DebtStage.CLAIM_READY, at=now, document_file_path=built.file_path)
    db.add(action)
    db.flush()
    missing = ""
    if built.missing:
        missing = "כדי להשלים את התיק חסרים המסמכים: " + ", ".join(item.title for item in built.items
                                                                     if item.mandatory and not item.present) + ".\n"
    text = (f"שלום, ריכוז המסמכים בעניין החוב של דירה {unit.number} ({ils(case.total_agorot)} ₪) מוכן בלוח הבקרה.\n"
            f"{missing}"
            f"ההחלטה אם להגיש תביעה למפקח על רישום המקרקעין היא של הנציגות בלבד, והנציגות היא שמגישה אותה, "
            f"בעצמה או באמצעות עורך דין.\n{notify.signature()}")
    rows = notify.send_committee(db, case.building_id, notify.T_COMMITTEE_CLAIM_FILE, text,
                                 {"unit_number": unit.number, "debt_total": ils(case.total_agorot),
                                  "debt_case_id": case.id, "complete": built.complete,
                                  "file_text": f"ריכוז המסמכים בעניין החוב של דירה {unit.number} מוכן"
                                               + ("" if built.complete else ", וחסרים בו מסמכים")})
    action.delivery_proof = "committee;" + (notify.proof(rows) or "")
    return action


def _perform(db: Session, case: DebtCase, stage: DebtStage, items: list[DebtItem], now: datetime) -> DebtAction:
    if stage in (DebtStage.REMINDER1, DebtStage.REMINDER2):
        action = _stage_reminder(db, case, stage, items, now)
    elif stage == DebtStage.NOTICE:
        action = _stage_notice(db, case, items, now)
    elif stage == DebtStage.PERSONAL:
        action = _stage_personal(db, case, now)
    elif stage == DebtStage.WARNING_LETTER:
        action = _stage_prepare_warning_letter(db, case, items, now)
    elif stage == DebtStage.CLAIM_READY:
        action = _stage_claim_ready(db, case, now)
    else:  # pragma: no cover
        raise BillingError(f"not a ladder stage: {stage}")
    case.stage = stage
    case.stage_due_at = _next_due(case, stage, to_local(now).date())
    db.flush()
    return action


# ----------------------------------------------------------------------------
# Payment plans
# ----------------------------------------------------------------------------
def _installments(plan: PaymentPlan) -> list[tuple[date, int]]:
    return [(date.fromisoformat(str(i["due_date"])), int(i["amount_agorot"])) for i in (plan.installments_json or [])]


def paid_since(db: Session, unit_id: int, since: datetime) -> int:
    return db.scalar(select(func.coalesce(func.sum(Payment.amount_agorot), 0))
                     .where(Payment.unit_id == unit_id, Payment.received_at >= since)) or 0


def create_payment_plan(db: Session, debt_case_id: int, installments: list[dict], approved_by_person_id: int,
                        now: datetime | None = None) -> PaymentPlan:
    """Record a payment plan that a committee member approved (plan 4.6: the system and
    the agent never offer or approve one on their own). It freezes the ladder.

    installments: [{"due_date": "2027-02-10", "amount_agorot": 35000}, ...]; the amounts
    must add up to the unit's overdue debt. While the plan is kept the ladder waits. The
    unit must pay the instalments AND its new monthly charges (see plan_required); the
    day after it falls behind, the plan is marked broken and the ladder goes on."""
    case = db.get(DebtCase, debt_case_id)
    if case is None or case.stage == DebtStage.CLOSED:
        raise BillingError("open debt case not found")
    if not common.is_committee_approver(db, case.building_id, approved_by_person_id):
        raise BillingError("a payment plan needs the approval of a committee member of this building")
    if _is_party(db, case.unit_id, approved_by_person_id):
        raise BillingError("a committee member cannot approve a payment plan for their own unit")
    if active_plan(db, case.id) is not None:
        raise BillingError("the case already has an active payment plan")
    now = ensure_utc(now) if now else utcnow()
    today = to_local(now).date()
    parsed: list[tuple[date, int]] = []
    try:
        for item in installments or []:
            due = item["due_date"] if isinstance(item["due_date"], date) else date.fromisoformat(str(item["due_date"]))
            amount = item["amount_agorot"]
            if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
                raise BillingError("every instalment needs a positive integer amount_agorot")
            parsed.append((due, amount))
    except (KeyError, TypeError, ValueError) as exc:
        raise BillingError("installments must be a list of {due_date, amount_agorot}") from exc
    if not parsed:
        raise BillingError("a payment plan needs at least one instalment")
    if parsed != sorted(parsed, key=lambda i: i[0]) or parsed[0][0] < today:
        raise BillingError("instalment dates must be in order and not in the past")
    total = overdue_total(db, case.unit_id, today)
    if sum(amount for _due, amount in parsed) != total:
        raise BillingError(f"the instalments must add up to the overdue debt ({ils(total)} NIS)")
    case.total_agorot = total
    plan = PaymentPlan(debt_case_id=case.id, approved_by_person_id=approved_by_person_id, status=PLAN_ACTIVE,
                       installments_json=[{"due_date": due.isoformat(), "amount_agorot": amount} for due, amount in parsed])
    db.add(plan)
    case.frozen_until = local_to_utc(parsed[-1][0] + timedelta(days=1), time(0, 0))
    db.flush()
    audit.record(db, action="payment_plan_approved", entity="debt_cases", entity_id=case.id,
                 building_id=case.building_id, actor_name=f"person:{approved_by_person_id}",
                 after={"payment_plan_id": plan.id, "total_agorot": total, "installments": len(parsed)})
    return plan


def _is_party(db: Session, unit_id: int, person_id: int | None) -> bool:
    """Is this person an owner or the payer of the unit (so must not approve its own case)?"""
    return person_id is not None and any(p.id == person_id for p in common.unit_people(db, unit_id))


def plan_required(db: Session, case: DebtCase, plan: PaymentPlan, today: date) -> int:
    """What the unit should have paid since the plan was approved, as of `today`: the
    instalments whose date has passed, plus every charge that fell due after the plan
    was made (the plan covers the old debt; the current months must still be paid)."""
    plan_day = to_local(plan.created_at).date()
    required = sum(amount for due, amount in _installments(plan) if due < today)
    for charge in db.scalars(select(Charge).where(Charge.unit_id == case.unit_id)):
        due = charge.due_date or anchor_date(charge)
        if charge.status.value != "cancelled" and plan_day < due < today:
            required += charge.amount_agorot
    return required


def _check_plan(db: Session, case: DebtCase, plan: PaymentPlan, now: datetime) -> bool:
    """True while the plan still freezes the case. The plan ends as completed the day
    after its last instalment if everything required was paid, and as broken the day
    after any required amount was missed."""
    today = to_local(now).date()
    schedule = _installments(plan)
    paid = paid_since(db, case.unit_id, plan.created_at)
    required = plan_required(db, case, plan, today)
    if paid < required:
        plan.status = PLAN_BROKEN
        case.frozen_until = None
        db.flush()
        unit = db.get(Unit, case.unit_id)
        audit.record(db, action="payment_plan_broken", entity="debt_cases", entity_id=case.id,
                     building_id=case.building_id, after={"payment_plan_id": plan.id, "paid_agorot": paid,
                                                          "required_agorot": required})
        text = (f"שלום, הסדר התשלומים של דירה {unit.number} לא קוים: עד היום היו אמורים להתקבל "
                f"{ils(required)} ₪ והתקבלו {ils(paid)} ₪. הטיפול בחוב ממשיך מהשלב שבו נעצר.\n{notify.signature()}")
        notify.send_committee(db, case.building_id, notify.T_COMMITTEE_DEBT, text,
                              {"unit_number": unit.number, "debt_case_id": case.id, "debt_total": ils(case.total_agorot),
                               "update_text": "הסדר התשלומים לא קוים, והטיפול בחוב ממשיך מהשלב שבו נעצר"})
        return False
    if today > schedule[-1][0]:
        plan.status = PLAN_COMPLETED
        case.frozen_until = None
        db.flush()
        return False
    return True


@dataclass
class BrokenPlan:
    """A payment plan that was not kept, and what was missed the day it broke."""
    plan: PaymentPlan
    broken_on: date | None                  # the local day the daily run found it broken
    required_agorot: int | None             # what should have come in by then: instalments + current charges
    paid_agorot: int | None
    installments: list[dict]                # {"due_date", "amount_agorot", "was_due": its date had passed}

    @property
    def missing_agorot(self) -> int | None:
        if self.required_agorot is None or self.paid_agorot is None:
            return None
        return max(self.required_agorot - self.paid_agorot, 0)


def broken_plan(db: Session, case_id: int) -> BrokenPlan | None:
    """The case's latest payment plan when it ended broken (None once a newer plan replaced
    it). The amounts are the ones written to the audit log the day it broke (_check_plan)."""
    plan = db.scalars(select(PaymentPlan).where(PaymentPlan.debt_case_id == case_id).order_by(PaymentPlan.id.desc())).first()
    if plan is None or plan.status != PLAN_BROKEN:
        return None
    entries = db.scalars(select(audit.AuditLog).where(
        audit.AuditLog.action == "payment_plan_broken", audit.AuditLog.entity == "debt_cases",
        audit.AuditLog.entity_id == case_id).order_by(audit.AuditLog.id.desc()))
    row = next((e for e in entries if (e.after_json or {}).get("payment_plan_id") == plan.id), None)
    info = (row.after_json or {}) if row is not None else {}
    broken_on = to_local(row.at).date() if row is not None else None
    return BrokenPlan(plan=plan, broken_on=broken_on, required_agorot=info.get("required_agorot"),
                      paid_agorot=info.get("paid_agorot"),
                      installments=[{"due_date": due, "amount_agorot": amount,
                                     "was_due": broken_on is not None and due < broken_on}
                                    for due, amount in _installments(plan)])


def record_contact(db: Session, debt_case_id: int, person_id: int | None, note: str, channel: str = "phone") -> None:
    """Note a personal contact with the debtor (the day-45 call, an answer that came in).
    It appears in the contact log of the claim file."""
    case = db.get(DebtCase, debt_case_id)
    if case is None:
        raise BillingError("debt case not found")
    if not (note or "").strip():
        raise BillingError("the note is empty")
    audit.record(db, action="debt_contact", entity="debt_cases", entity_id=case.id, building_id=case.building_id,
                 actor_name=f"person:{person_id}" if person_id else None,
                 after={"channel": channel[:30], "note": note.strip()[:1000]})


# ----------------------------------------------------------------------------
# The daily run
# ----------------------------------------------------------------------------
def advance_case(db: Session, case: DebtCase, now: datetime) -> DebtAction | None:
    """Do the next step of one case if it is due. Returns the action taken, if any."""
    now = ensure_utc(now)
    today = to_local(now).date()
    if case.stage == DebtStage.CLOSED:
        return None
    items = overdue_items(db, case.unit_id, today)
    total = sum(i.balance_agorot for i in items)
    plan = active_plan(db, case.id)
    if plan is not None and _check_plan(db, case, plan, now):
        if case.total_agorot != total:
            case.total_agorot = total
        return None                             # frozen by a payment plan that is being kept
    if total <= 0:
        case.total_agorot = 0
        close_case(db, case, "paid")
        return None
    if case.total_agorot != total:
        case.total_agorot = total
    if plan is None and case.frozen_until is not None:
        if now < case.frozen_until:
            return None
        case.frozen_until = None
    if case.stage == DebtStage.CLAIM_READY:
        return None
    if case.stage == DebtStage.WARNING_LETTER:
        letter = last_action(db, case.id, DebtStage.WARNING_LETTER)
        if letter is None or letter.approved_by_person_id is None:
            return None                         # waits for a committee member's approval
        delivery = letter_delivery(db, case, letter)
        if not delivery.delivered:
            # The letter did not reach the owner: no claim file on its strength. The committee
            # is told once, when the days to pay are over and the case would have moved on.
            if today > to_local(letter.at).date() + timedelta(days=WARNING_LETTER_DAYS_TO_PAY):
                _note_held_letter(db, case, letter, delivery)
            return None
        if today <= claim_wait_from(letter, delivery) + timedelta(days=WARNING_LETTER_DAYS_TO_PAY):
            return None                         # the owner still has time to pay
    if case.stage_due_at is not None and now < case.stage_due_at:
        return None
    following = LADDER[LADDER.index(case.stage) + 1]
    return _perform(db, case, following, items, now)


def _open_new_case(db: Session, unit: Unit, now: datetime) -> DebtAction | None:
    today = to_local(now).date()
    items = overdue_items(db, unit.id, today)
    if not items:
        return None
    oldest = min(anchor_date(item.charge) for item in items)
    if (today - oldest).days < STAGE_DAYS[DebtStage.REMINDER1]:
        return None
    case = DebtCase(building_id=unit.building_id, unit_id=unit.id, opened_at=now, stage=DebtStage.REMINDER1,
                    total_agorot=sum(i.balance_agorot for i in items))
    db.add(case)
    db.flush()
    return _perform(db, case, DebtStage.REMINDER1, items, now)


@dataclass
class LadderRun:
    actions: list[int] = field(default_factory=list)        # debt_action ids
    opened: list[int] = field(default_factory=list)         # debt_case ids
    closed: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def run_ladder(db: Session, now: datetime | None = None, building_id: int | None = None) -> LadderRun:
    """Body of the daily `debt_ladder` job: advance every open case, then open cases
    for units that reached day 10. A failure on one unit does not stop the others."""
    now = ensure_utc(now) if now else utcnow()
    run = LadderRun()
    buildings = [b for b in common.billable_buildings(db) if building_id is None or b.id == building_id]
    for building in buildings:
        for case in open_cases(db, building.id):
            try:
                with db.begin_nested():
                    action = advance_case(db, case, now)
                    if action is not None:
                        run.actions.append(action.id)
                    if case.stage == DebtStage.CLOSED:
                        run.closed.append(case.id)
            except Exception as exc:  # noqa: BLE001 - recorded; the next daily run tries again
                log.exception("debt ladder failed for case %s", case.id)
                run.errors.append(f"case {case.id}: {type(exc).__name__}: {exc}")
        with_case = {c.unit_id for c in open_cases(db, building.id)}
        for unit in db.scalars(select(Unit).where(Unit.building_id == building.id).order_by(Unit.id)):
            if unit.id in with_case:
                continue
            try:
                with db.begin_nested():
                    action = _open_new_case(db, unit, now)
                    if action is not None:
                        run.actions.append(action.id)
                        run.opened.append(action.debt_case_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("debt ladder failed for unit %s", unit.id)
                run.errors.append(f"unit {unit.id}: {type(exc).__name__}: {exc}")
    for message in run.errors:
        audit.record(db, action="debt_ladder_error", entity="debt_cases", after={"error": message[:500]})
    db.flush()
    return run


def build_claim_file(db: Session, debt_case_id: int, now: datetime | None = None):
    """The claim file (ZIP) of a debt case; see app/billing/claim_file.py."""
    from app.billing import claim_file

    return claim_file.build_claim_file(db, debt_case_id, now=now)
