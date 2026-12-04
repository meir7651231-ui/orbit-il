"""One received e-mail, from the provider's POST to bills and notices (package 10).

    receive()  building from the recipient token -> idempotency -> the original and the
               attachments stored through app.core.files -> the trust decision
    process()  only for a trusted (or manually released) message: what is it? -> bill /
               notice / other -> rows that wait for a person, or (bills, when allowed) an expense

Message content is data at every step: the text is matched against fixed word lists and
labels, and may be shown to the LLM provider as a fenced document (app.intake.llm_extract).
No field of a message selects a building, a sender's approval, a vendor or an action; the
building comes from the secret token in the recipient address alone.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.base import InboundEmail
from app.core import audit, files
from app.core.models import MailAttachment, MailMessage, MailSender, UtilityBill, UtilityNotice
from app.core.timeutil import local_today, utcnow
from app.intake import UTILITY_HE, bills, files_check, llm_extract, notify, parsers, pdf_text, trust

MAX_TEXT_CHARS = 200_000


@dataclass
class Result:
    message: MailMessage | None
    created: bool
    bills: list[UtilityBill] = field(default_factory=list)
    notices: list[UtilityNotice] = field(default_factory=list)


def receive(db: Session, email: InboundEmail) -> Result:
    building_id = trust.building_for_recipient(db, email.recipient)
    if building_id is None:
        # Not one of our addresses: nothing of the message is kept (it may be anything, from anyone).
        audit.record(db, action="mail_unknown_recipient", entity="mail_messages", actor_name="provider:inbound_email",
                     after={"recipient_sha256": hashlib.sha256(email.recipient.lower().encode()).hexdigest()[:16]})
        return Result(None, False)
    existing = db.scalar(select(MailMessage).where(MailMessage.building_id == building_id,
                                                   MailMessage.provider_message_id == email.provider_message_id))
    if existing is not None:
        return Result(existing, False)

    name, address = trust.clean_address(email.from_header)
    try:
        with db.begin_nested():
            message = MailMessage(
                building_id=building_id, provider_message_id=email.provider_message_id, recipient=email.recipient[:300],
                envelope_sender=email.envelope_sender[:300], from_address=address or email.from_header[:300], from_name=name,
                subject=email.subject[:500], received_at=email.received_at, status="received",
                auth_json={"spf": email.spf, "dkim": email.dkim})
            db.add(message)
            db.flush()
    except IntegrityError:                    # the same message arrived concurrently
        return Result(db.scalar(select(MailMessage).where(MailMessage.building_id == building_id,
                                                          MailMessage.provider_message_id == email.provider_message_id)), False)
    storage = files.get_storage()
    original = {"provider_message_id": email.provider_message_id, "recipient": email.recipient,
                "envelope_sender": email.envelope_sender, "from": email.from_header, "subject": email.subject,
                "received_at": email.received_at.isoformat(), "spf": email.spf, "dkim": email.dkim,
                "headers": [list(pair) for pair in email.headers][:200], "text": email.text[:MAX_TEXT_CHARS],
                "attachments": [{"filename": a.filename, "content_type": a.content_type, "size": len(a.data)}
                                for a in email.attachments]}
    message.original_file_path = storage.save(files.building_key(building_id, "mail", f"message-{message.id}.json"),
                                              json.dumps(original, ensure_ascii=False, indent=1).encode("utf-8"))
    refused: list[str] = []
    for index, item in enumerate(email.attachments):
        reason = files_check.refusal(item.filename, item.data)
        if reason is None and index >= files_check.MAX_ATTACHMENTS:
            reason = "יותר מדי קבצים בהודעה אחת."
        row = MailAttachment(message_id=message.id, building_id=building_id, filename=files.safe_filename(item.filename),
                             content_type=(item.content_type or "")[:100], size_bytes=len(item.data),
                             sha256=hashlib.sha256(item.data).hexdigest(), refused_reason=reason)
        if reason is None:
            row.file_path = storage.save(files.building_key(building_id, "mail", item.filename), item.data)
        else:
            refused.append(f"{row.filename[:40]}: {reason}")       # a file name is the sender's text: keep it short
        db.add(row)
    db.flush()
    audit.record(db, action="mail_received", entity="mail_messages", entity_id=message.id, building_id=building_id,
                 actor_name="provider:inbound_email",
                 after={"from": message.from_address, "subject": message.subject, "attachments": len(email.attachments),
                        "refused": len(refused), "spf": email.spf, "dkim": email.dkim})

    sender, reason = trust.judge(db, building_id, email.from_header, email.envelope_sender, email.spf, email.dkim)
    if sender is None:
        return _quarantine(db, message, reason or "")
    extra = [f"קובץ מצורף לא נשמר: {line}" for line in refused]
    return process(db, message, email.text, sender=sender, trusted=not refused, extra=extra)


def _quarantine(db: Session, message: MailMessage, reason: str) -> Result:
    message.status, message.reason = "quarantined", reason
    db.flush()
    audit.record(db, action="mail_quarantined", entity="mail_messages", entity_id=message.id,
                 building_id=message.building_id, actor_name="system", after={"reason": reason})
    notify.waiting_mail(db, message.building_id, reason)
    return Result(message, True)


def stored_text(message: MailMessage) -> str:
    """The body of a stored message (for processing after a person released it)."""
    if not message.original_file_path:
        return ""
    try:
        return str(json.loads(files.get_storage().read(message.original_file_path).decode("utf-8")).get("text") or "")
    except (OSError, ValueError):
        return ""


def attachments_of(db: Session, message_id: int) -> list[MailAttachment]:
    return list(db.scalars(select(MailAttachment).where(MailAttachment.message_id == message_id).order_by(MailAttachment.id)))


def process(db: Session, message: MailMessage, body_text: str, *, sender: MailSender | None, trusted: bool,
            extra: list[str] | None = None) -> Result:
    """Classify and read. `trusted` False (a released message, a refused attachment) means
    that nothing is recorded without a person, whatever the settings say."""
    result = Result(message, True)
    questions = list(extra or [])
    reasons: list[str] = []
    subject_and_body = f"{message.subject or ''}\n{body_text or ''}"
    if parsers.asks_payment_change(subject_and_body):
        questions.append("ההודעה מבקשת לשנות פרטי תשלום או חשבון בנק של ספק. המערכת אינה משנה פרטי תשלום לפי דוא\"ל. "
                         "יש לאמת מול הספק במספר טלפון מוכר לפני כל תשלום.")
        notify.to_owner(db, "mail_payment_change_request",
                        "התקבלה בדוא\"ל בקשה לשינוי פרטי תשלום של ספק. לא בוצע שינוי. ייתכן ניסיון הונאה.",
                        building_id=message.building_id, detail={"message_id": message.id},
                        dedupe_key=f"payment_change:{message.id}")
    kinds: set[str] = set()
    for attachment in attachments_of(db, message.id):
        if attachment.file_path is None:
            continue
        if not attachment.filename.lower().endswith(".pdf"):
            reasons.append(f"{attachment.filename}: תמונה. המערכת אינה קוראת תמונות; יש להקליד את הנתונים.")
            result.bills.append(_blank_bill(db, message, attachment, sender, questions, "הקובץ הוא תמונה ולא נקרא אוטומטית."))
            kinds.add("bill")
            continue
        try:
            text = pdf_text.extract(files.get_storage().read(attachment.file_path))
        except pdf_text.Unreadable as exc:
            reasons.append(f"{attachment.filename}: {exc}")
            continue
        if not text:
            reasons.append(f"{attachment.filename}: מסמך סרוק בלי שכבת טקסט. המערכת אינה מנחשת; יש להקליד את הנתונים.")
            result.bills.append(_blank_bill(db, message, attachment, sender, questions,
                                            "המסמך סרוק (אין בו טקסט לקריאה). יש להקליד את הנתונים מהקובץ."))
            kinds.add("bill")
            continue
        kind = _handle_document(db, message, attachment, text, sender, trusted, questions, result)
        kinds.add(kind)
    if not result.bills and not result.notices:
        notice = parsers.notice_type(subject_and_body)
        if notice is not None:
            result.notices.append(_notice(db, message, notice, subject_and_body, parsers.utility_of(subject_and_body), sender))
            kinds.add("notice")
    for bill in result.bills:
        if bill.status == "pending_review":
            reasons.append(f"חשבון {bill.document_number or bill.id} ממתין לאישור.")
    message.kind = "bill" if "bill" in kinds else "notice" if "notice" in kinds else "other"
    if questions and not result.bills:
        reasons.extend(questions)
    message.status = "needs_review" if reasons else "processed"
    message.reason = " ".join(reasons)[:2000] or None
    db.flush()
    if message.status == "needs_review":
        notify.waiting_mail(db, message.building_id, reasons[0])
    return result


def _blank_bill(db: Session, message: MailMessage, attachment: MailAttachment, sender: MailSender | None,
                questions: list[str], why: str) -> UtilityBill:
    """A bill row with no data: the file is there, a person types the numbers."""
    parsed = parsers.ParsedBill(profile="none", utility=(sender.utility if sender and sender.utility else "other"))
    bill = bills.from_parsed(db, message.building_id, parsed, message_id=message.id, attachment_id=attachment.id,
                             file_path=attachment.file_path, sha256=attachment.sha256, sender=sender)
    duplicate = bills.find_duplicate(db, bill)
    if duplicate is not None:
        bill.status, bill.issues_json = "duplicate", [f"הקובץ כבר התקבל (חשבון {duplicate.document_number or duplicate.id})."]
    else:
        bill.issues_json = [why, *questions]
    db.flush()
    return bill


def _handle_document(db: Session, message: MailMessage, attachment: MailAttachment, text: str, sender: MailSender | None,
                     trusted: bool, questions: list[str], result: Result) -> str:
    extra = list(questions)
    if parsers.asks_payment_change(text):
        extra.append("המסמך מבקש לשנות פרטי תשלום או חשבון בנק. המערכת אינה משנה פרטי תשלום לפי מסמך שהגיע בדוא\"ל.")
    notice = parsers.notice_type(text)
    is_bill = parsers.looks_like_bill(text)
    parsed = parsers.parse(text) if is_bill else None
    if notice is not None and parsed is not None and parsed.amount_agorot is None:
        is_bill, parsed = False, None            # a notice that mentions a bill, with nothing to pay in it
    llm_fields = None
    if parsed is None or parsed.missing:
        llm_fields = llm_extract.read(text)
    if is_bill or (llm_fields and llm_fields["kind"] == "bill" and notice is None):
        if parsed is None or (parsed.missing and llm_fields and llm_fields["kind"] == "bill"):
            candidate = llm_extract.to_parsed(llm_fields) if llm_fields else parsed
            if parsed is not None and candidate is not None and candidate is not parsed:
                # the fixed parser's own readings win; the model only fills what is missing
                for name in ("document_number", "amount_agorot", "amount_net_agorot", "vat_agorot", "period_start",
                             "period_end", "due_date", "issue_date", "consumption_milli", "consumption_unit",
                             "meter_number", "contract_number", "supplier_name"):
                    if getattr(parsed, name) is not None:
                        setattr(candidate, name, getattr(parsed, name))
                if parsed.utility != "other":
                    candidate.utility = parsed.utility
                candidate.missing = [n for n in ("document_number", "amount_agorot") if getattr(candidate, n) is None]
            parsed = candidate
        bill = bills.from_parsed(db, message.building_id, parsed, message_id=message.id, attachment_id=attachment.id,
                                 file_path=attachment.file_path, sha256=attachment.sha256, sender=sender)
        result.bills.append(bills.review(db, bill, trusted=trusted, extra=extra))
        return "bill"
    if notice is None and llm_fields and llm_fields["kind"] == "notice" and llm_fields["notice_type"]:
        notice = llm_fields["notice_type"]
    if notice is not None:
        utility = parsers.utility_of(text)
        result.notices.append(_notice(db, message, notice, text, utility, sender))
        return "notice"
    return "other"


def _notice(db: Session, message: MailMessage, notice_type: str, text: str, utility: str, sender: MailSender | None) -> UtilityNotice:
    if utility == "other" and sender is not None and sender.utility:
        utility = sender.utility
    dates = [d for d in parsers.parse_dates(text) if d >= local_today()]
    summary = " ".join(parsers.normalize(text).split())[:600]
    row = UtilityNotice(building_id=message.building_id, message_id=message.id, utility=utility, notice_type=notice_type,
                        summary=summary, event_date=min(dates) if dates else None, status="open")
    db.add(row)
    db.flush()
    audit.record(db, action="utility_notice_received", entity="utility_notices", entity_id=row.id,
                 building_id=message.building_id, after={"type": notice_type, "utility": utility})
    name = UTILITY_HE.get(utility, utility)
    if notice_type == "abnormal_consumption":
        text_he = (f"התקבלה מהספק הודעה על צריכה חריגה ({name}). {bills.next_step_text(utility)}")
        notify.both(db, message.building_id, "utility_abnormal_notice", text_he, dedupe_key=f"notice:{row.id}",
                    detail={"notice_id": row.id})
    elif notice_type == "planned_outage":
        when = f" בתאריך {row.event_date.day}.{row.event_date.month}.{row.event_date.year}" if row.event_date else ""
        notify.both(db, message.building_id, "utility_planned_outage",
                    f"התקבלה מהספק הודעה על הפסקה מתוכננת ({name}){when}. ההודעה המלאה בתור הדואר של הבניין. "
                    "הודעה לדיירים נשלחת רק אם הנציגות מחליטה על כך.", dedupe_key=f"notice:{row.id}",
                    detail={"notice_id": row.id})
    return row


# ---- a person's decisions on a waiting message ----------------------------------------------
def release(db: Session, message: MailMessage, *, person_id: int) -> Result:
    """A person looked at a quarantined message and asks to read it this once. Bills that come
    out of it always wait for confirmation; the sender is NOT approved by this."""
    if message.status != "quarantined":
        raise bills.BillError("אפשר לשחרר רק הודעה שנמצאת בהסגר.")
    message.decided_by_person_id, message.decided_at = person_id, utcnow()
    audit.record(db, action="mail_released", entity="mail_messages", entity_id=message.id, building_id=message.building_id,
                 actor_name=f"person:{person_id}", after={"was": message.reason})
    sender = trust.match_sender(db, message.building_id, message.from_address or "")
    return process(db, message, stored_text(message), sender=sender, trusted=False,
                   extra=["ההודעה שוחררה מהסגר בידי אדם; השולח לא אומת אוטומטית."])


def reject_message(db: Session, message: MailMessage, *, person_id: int) -> MailMessage:
    if message.status not in ("quarantined", "needs_review"):
        raise bills.BillError("אפשר לדחות רק הודעה שממתינה.")
    for bill in db.scalars(select(UtilityBill).where(UtilityBill.message_id == message.id, UtilityBill.status == "pending_review")):
        bills.reject(db, bill, person_id=person_id, note="the message was rejected")
    message.status, message.decided_by_person_id, message.decided_at = "rejected", person_id, utcnow()
    db.flush()
    audit.record(db, action="mail_rejected", entity="mail_messages", entity_id=message.id, building_id=message.building_id,
                 actor_name=f"person:{person_id}")
    return message


def settle(db: Session, message_id: int | None) -> None:
    """After a decision on a bill: a message with nothing left waiting is done."""
    message = db.get(MailMessage, message_id) if message_id else None
    if message is None or message.status != "needs_review":
        return
    waiting = db.scalar(select(UtilityBill.id).where(UtilityBill.message_id == message.id,
                                                     UtilityBill.status == "pending_review").limit(1))
    if waiting is None:
        message.status = "processed"
        db.flush()
