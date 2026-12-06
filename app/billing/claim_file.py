"""The claim file: one ZIP per debt case with the 17 items of
01-legal/claim-file-checklist.md, named exactly as the checklist names them.

It is a collection of the committee's existing records about one unit's debt. It is
not a statement of claim: the committee alone decides whether to file, and files it
itself or through a lawyer (the checklist's own introduction is copied into the index
and the read-me unchanged).

Items the committee uploads (5, 6, 7, 8, 12) come from the `documents` table. A missing
mandatory item does not stop the ZIP from being built: the file is marked incomplete
and the index, the read-me and the result list what is missing.
"""
from __future__ import annotations

import io
import re
import zipfile
from base64 import b64encode
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.billing import common, debt, ledger, payments
from app.billing.common import BillingError, ils
from app.core import audit, documents, files
from app.core.models import (
    Agreement,
    AgreementType,
    AuditLog,
    Building,
    BylawsType,
    Conversation,
    DebtAction,
    DebtCase,
    DebtStage,
    Document,
    DocumentType,
    Message,
    MessageDirection,
    Outbox,
    PaymentPlan,
    Person,
    Unit,
)
from app.core.timeutil import ensure_utc, format_date, format_datetime, format_period, to_local, utcnow

CHECKLIST = "claim-file-checklist"
STAGE_HE = {"reminder1": "תזכורת ראשונה", "reminder2": "תזכורת שנייה", "notice": "הודעת פיגור רשמית",
            "personal": "העברה לטיפול אישי של הנציגות", "warning_letter": "מכתב התראה לפני תביעה",
            "claim_ready": "הכנת תיק המסמכים", "closed": "סגירה"}
PLAN_STATUS_HE = {"active": "פעיל", "broken": "הופר", "completed": "הושלם", "cancelled": "בוטל"}
DELIVERY_HE = {"sent": "נשלחה", "delivered": "נמסרה", "read": "נקראה", "failed": "נכשלה", "queued": "ממתינה לשליחה"}

# (number, file stem, title, mandatory rule): the table of claim-file-checklist.md
ITEMS: list[tuple[int, str, str, str]] = [
    (1, "01-index", "דף פתיחה ורשימת המסמכים", "yes"),
    (2, "02-facts-summary", "תמצית העובדות", "yes"),
    (3, "03-unit-ledger", "כרטסת הדירה", "yes"),
    (4, "04-debt-calculation", "חישוב החוב", "yes"),
    (5, "05-fee-resolution", "החלטת האסיפה הכללית על גובה התשלום החודשי", "yes"),
    (6, "06-committee-appointment", "פרוטוקול מינוי הנציגות", "yes"),
    (7, "07-bylaws", "התקנון החל על הבית", "yes"),
    (8, "08-ownership", "נסח רישום מקרקעין של הדירה", "yes"),
    (9, "09-reminders", "העתקי תזכורת 1 ותזכורת 2", "yes"),
    (10, "10-arrears-notice", "העתק הודעת הפיגור הרשמית", "yes"),
    (11, "11-warning-letter", "העתק מכתב ההתראה לפני תביעה ותיעוד האישור", "yes"),
    (12, "12-delivery-proof", "אישורי מסירה", "yes"),
    (13, "13-contact-log", "יומן הפניות לבעל הדירה", "yes"),
    (14, "14-payment-plan", "הסדר תשלומים", "if_plan"),
    (15, "15-management-agreement", "הסכם הניהול והחלטת האסיפה", "optional"),
    (16, "16-expenses-summary", "דוח הכנסות והוצאות לתקופת החוב", "optional"),
    (17, "17-readme", "הסבר לנציגות", "yes"),
]


@dataclass
class ClaimItem:
    number: int
    filename: str
    title: str
    mandatory: bool
    present: bool
    note: str = ""


@dataclass
class ClaimFile:
    debt_case_id: int
    zip_bytes: bytes = b""
    file_path: str | None = None
    items: list[ClaimItem] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)
    filenames: list[str] = field(default_factory=list)

    @property
    def missing(self) -> list[str]:
        """File names of mandatory items that are not in the ZIP."""
        return [item.filename for item in self.items if item.mandatory and not item.present]

    @property
    def complete(self) -> bool:
        return not self.missing

    @property
    def ready(self) -> bool:
        """Complete, and every check of the checklist's last section passes."""
        return self.complete and all(self.checks.values())


# ---- PDF helpers ---------------------------------------------------------------
def _pdf(html: str, title: str) -> bytes:
    return documents.html_to_pdf(html, title=title)


def merge_pdfs(parts: list[bytes]) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for part in parts:
        writer.append(PdfReader(io.BytesIO(part)))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _as_pdf(data: bytes, suffix: str, title: str) -> bytes | None:
    """An uploaded file as PDF: PDFs as they are, images on a page; None for other types."""
    suffix = suffix.lower()
    if suffix == ".pdf" or data[:5] == b"%PDF-":
        return data
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(suffix)
    if mime is None:
        return None
    uri = f"data:{mime};base64,{b64encode(data).decode('ascii')}"
    return _pdf(f"<h2>{escape(title)}</h2><p><img src=\"{uri}\" style=\"max-width:100%\"></p>", title)


def _uploaded(db: Session, building_id: int, doc_type: DocumentType, *, unit_id: int | None = None,
              debt_case_id: int | None = None) -> list[Document]:
    stmt = select(Document).where(Document.building_id == building_id, Document.doc_type == doc_type)
    if unit_id is not None:
        stmt = stmt.where(Document.unit_id == unit_id)
    if debt_case_id is not None:
        stmt = stmt.where(Document.debt_case_id == debt_case_id)
    storage = files.get_storage()
    return [d for d in db.scalars(stmt.order_by(Document.uploaded_at, Document.id)) if storage.exists(d.file_path)]


def _stored(path: str | None) -> bytes | None:
    storage = files.get_storage()
    if not path or not storage.exists(path):
        return None
    return storage.read(path)


def _outbox_rows(db: Session, proof: str | None) -> list[Outbox]:
    rows = []
    for part in (proof or "").replace(";", " ").split():
        if part.startswith("whatsapp:outbox:"):
            for raw in part[len("whatsapp:outbox:"):].split(","):
                if raw.isdigit():
                    row = db.get(Outbox, int(raw))
                    if row is not None:
                        rows.append(row)
    return rows


def _delivery_text(db: Session, action: DebtAction) -> str:
    rows = _outbox_rows(db, action.delivery_proof)
    if not rows:
        return escape(action.delivery_proof or "אין תיעוד מסירה במערכת")
    lines = []
    for row in rows:
        status = row.delivery_status or row.status.value
        when = format_datetime(row.sent_at) if row.sent_at else "טרם נשלחה"
        lines.append(f"וואטסאפ למספר {escape(row.to_phone)}: {escape(DELIVERY_HE.get(status, status))} ({when})")
    return "<br>".join(lines)


def _preamble(db: Session, case: DebtCase) -> str:
    """The checklist's own introduction (title, draft mark, what the file is and is not),
    filled and unchanged."""
    text = documents.split_sections(documents.load_template(CHECKLIST))[0][1]
    context = documents.build_context(db, case.building_id, unit_id=case.unit_id, debt_case_id=case.id,
                                      only=documents.fields_in(text))
    filled, _missing = documents.fill(text, context, strict=False, for_markdown=True)
    return filled


def _section(db: Session, case: DebtCase, heading: str) -> str:
    text, _missing = documents.render_markdown(db, CHECKLIST, case.building_id, section=heading, strict=False,
                                               unit_id=case.unit_id, debt_case_id=case.id, recipient="owner")
    return text


# ---- the items -------------------------------------------------------------------
def build_claim_file(db: Session, debt_case_id: int, *, now: datetime | None = None, save: bool = True) -> ClaimFile:
    case = db.get(DebtCase, debt_case_id)
    if case is None:
        raise BillingError(f"debt case {debt_case_id} not found")
    now = ensure_utc(now) if now else utcnow()
    today = to_local(now).date()
    building = db.get(Building, case.building_id)
    unit = db.get(Unit, case.unit_id)
    owners = common.owners_of(db, unit.id)
    owner_names = " ו".join(o.full_name for o in owners) or "לא רשום"
    actions = debt.case_actions(db, case.id)
    items_due = debt.overdue_items(db, unit.id, today)
    total = sum(i.balance_agorot for i in items_due)
    if case.stage != DebtStage.CLOSED and case.total_agorot != total:
        case.total_agorot = total
        db.flush()
    statement = ledger.unit_statement(db, unit.id)
    plans = list(db.scalars(select(PaymentPlan).where(PaymentPlan.debt_case_id == case.id).order_by(PaymentPlan.id)))
    content: dict[str, bytes] = {}
    notes: dict[int, str] = {}
    head = f"<p>{escape(building.name)}, {escape(building.address)}, {escape(building.city)} · דירה {escape(unit.number)} · מספר פנייה {case.id}</p>"

    def by_stage(stage: DebtStage) -> list[DebtAction]:
        return [a for a in actions if a.stage == stage]

    # 2 facts summary: data only, no legal argument
    committee = ", ".join(p.full_name for p in common.committee_people(db, building.id)) or "לא רשומה"
    unpaid = [[format_period(i.charge.period) if common.PERIOD_RE.match(i.charge.period or "") else (i.charge.period or ""),
               documents.CHARGE_TYPE_HE.get(i.charge.type.value, ""), ils(i.charge.amount_agorot), ils(i.paid_agorot),
               ils(i.balance_agorot)] for i in items_due]
    sent = [[format_date(a.at), STAGE_HE.get(a.stage.value, a.stage.value)] for a in actions]
    fee_method = "לפי שטח הדירה" if building.fee_method.value == "by_area" else "סכום קבוע לדירה"
    content["02-facts-summary.pdf"] = _pdf(
        "<h1>תמצית העובדות</h1>" + head
        + "<p>המסמך מרכז נתונים מרישומי הנציגות בלבד. הוא אינו כולל טיעון משפטי.</p>"
        + f"<h2>הצדדים</h2><p>הנציגות: נציגות הבית המשותף {escape(building.name)}. חברי הנציגות: {escape(committee)}.<br>"
          f"בעל/ת הדירה: {escape(owner_names)}. הדירה: דירה {escape(unit.number)}, שטח {escape(str(unit.area_sqm or ''))} מ\"ר.</p>"
        + f"<h2>התשלום החודשי</h2><p>התשלום החודשי לדירה: {ils(unit.monthly_fee_agorot)} ₪. שיטת החישוב בבניין: {fee_method}. "
          "גובה התשלום נקבע בהחלטת האסיפה הכללית (פריט 5 בתיק).</p>"
        + "<h2>התשלומים שלא שולמו</h2>"
        + common.html_table(["חודש", "סוג החיוב", "סכום החיוב (₪)", "שולם על החשבון (₪)", "יתרה (₪)"], unpaid)
        + f"<p><strong>סך החוב ליום {format_date(today)}: {ils(total)} ₪</strong></p>"
        + "<h2>הפניות שנשלחו</h2>" + common.html_table(["תאריך", "פנייה"], sent), "תמצית העובדות")

    # 3 unit statement
    content["03-unit-ledger.pdf"] = ledger.unit_statement_pdf(db, unit.id)
    content["03-unit-ledger.csv"] = ledger.unit_statement_csv(db, unit.id)

    # 4 debt calculation
    not_due = [c for c in payments.open_charges(db, unit.id) if c.id not in {i.charge.id for i in items_due}]
    not_due_total = sum(payments.charge_balance(db, c) for c in not_due)
    credit = payments.unit_credit(db, unit.id)
    basis = (building.late_interest_basis or "").strip()
    interest_note = (f"ריבית והוצאות נדרשות לפי: {escape(basis)}." if basis
                     else "לא נרשם לבניין בסיס לדרישת ריבית, הצמדה או הוצאות, ולכן הן אינן כלולות בחישוב.")
    content["04-debt-calculation.pdf"] = _pdf(
        "<h1>חישוב החוב</h1>" + head
        + common.html_table(["חודש", "סוג החיוב", "סכום החיוב (₪)", "שולם על החשבון (₪)", "יתרה (₪)"], unpaid)
        + f"<p><strong>סך החוב שמועד תשלומו עבר, ליום {format_date(today)}: {ils(total)} ₪</strong></p>"
        + f"<p>{interest_note}</p>"
        + "<h2>התאמה לכרטסת הדירה</h2>"
        + common.html_table(["", "סכום (₪)"], [
            ["חוב שמועד תשלומו עבר", ils(total)],
            ["חיובים שמועד תשלומם טרם הגיע", ils(not_due_total)],
            ["יתרת זכות שלא שויכה לחיוב", ils(-credit)],
            ["יתרת הכרטסת (פריט 3)", ils(statement.balance_agorot)]]), "חישוב החוב")

    # 5, 6, 8 uploaded by the committee
    def uploaded_item(number: int, stem: str, title: str, docs: list[Document]) -> None:
        if not docs:
            return
        doc = docs[-1]                                          # the latest upload
        data = files.get_storage().read(doc.file_path)
        pdf = _as_pdf(data, Path(doc.file_path).suffix, title)
        if pdf is not None:
            content[f"{stem}.pdf"] = pdf
        else:
            content[f"{stem}{Path(doc.file_path).suffix.lower()}"] = data
            notes[number] = "הקובץ הועלה בפורמט שאינו PDF ונכלל כפי שהוא"

    uploaded_item(5, "05-fee-resolution", ITEMS[4][2], _uploaded(db, building.id, DocumentType.FEE_RESOLUTION))
    uploaded_item(6, "06-committee-appointment", ITEMS[5][2], _uploaded(db, building.id, DocumentType.COMMITTEE_APPOINTMENT))
    # 7 bylaws
    if building.bylaws_type == BylawsType.AGREED:
        uploaded_item(7, "07-bylaws", ITEMS[6][2], _uploaded(db, building.id, DocumentType.AGREED_BYLAWS))
    else:
        content["07-bylaws.pdf"] = _pdf(
            "<h1>התקנון החל על הבית</h1>" + head
            + "<p>לפי רישומי הנציגות, לבית המשותף אין תקנון מוסכם רשום, וחל עליו התקנון המצוי שבתוספת לחוק המקרקעין, התשכ\"ט-1969.</p>",
            "התקנון החל על הבית")
    uploaded_item(8, "08-ownership", ITEMS[7][2], _uploaded(db, building.id, DocumentType.LAND_REGISTRY_EXTRACT, unit_id=unit.id))

    # 9 reminders
    reminders = by_stage(DebtStage.REMINDER1) + by_stage(DebtStage.REMINDER2)
    if reminders:
        parts = ["<h1>העתקי התזכורות</h1>" + head]
        for action in reminders:
            stored = _stored(action.document_file_path)
            body = escape(stored.decode("utf-8")).replace("\n", "<br>") if stored else "נוסח ההודעה לא נשמר במערכת."
            parts.append(f"<h2>{STAGE_HE[action.stage.value]}, {format_datetime(action.at)}</h2>"
                         f"<blockquote>{body}</blockquote><p>מסירה: {_delivery_text(db, action)}</p>")
        content["09-reminders.pdf"] = _pdf("".join(parts), "העתקי התזכורות")

    # 10 arrears notice, 11 warning letter: a cover page and the letter itself
    def letter_item(stem: str, title: str, action: DebtAction | None, extra_html: str = "") -> None:
        if action is None:
            return
        cover = _pdf(f"<h1>{escape(title)}</h1>" + head
                     + f"<p>מועד המשלוח: {format_datetime(action.at)}<br>מסירה: {_delivery_text(db, action)}</p>" + extra_html,
                     title)
        letter = _stored(action.document_file_path)
        content[f"{stem}.pdf"] = merge_pdfs([cover, letter]) if letter and letter[:5] == b"%PDF-" else cover
        if not letter:
            notes[int(stem[:2])] = "קובץ המכתב לא נשמר במערכת; מצורף דף התיעוד בלבד"

    notices = by_stage(DebtStage.NOTICE)
    letter_item("10-arrears-notice", ITEMS[9][2], notices[-1] if notices else None)
    approved = [a for a in by_stage(DebtStage.WARNING_LETTER) if a.approved_by_person_id is not None]
    warning = approved[-1] if approved else None
    if warning is not None:
        approver = db.get(Person, warning.approved_by_person_id)
        letter_item("11-warning-letter", ITEMS[10][2], warning,
                    f"<p>המכתב אושר למשלוח בידי חבר/ת הנציגות {escape(approver.full_name if approver else '')} "
                    f"ביום {format_date(warning.at)}. המכתב מוען לבעל/ת הדירה: {escape(owner_names)}.</p>")

    # 12 delivery proof: uploaded registered-mail proof (mandatory) + WhatsApp statuses
    # (the same proofs that let the ladder go on: attached to the case, or to its unit since it opened)
    proofs = [d for d in debt.delivery_proofs(db, case) if files.get_storage().exists(d.file_path)]
    if proofs:
        rows = [[STAGE_HE.get(a.stage.value, a.stage.value), format_date(a.at), _delivery_text(db, a).replace("<br>", "; ")]
                for a in actions if a.stage in (DebtStage.NOTICE, DebtStage.WARNING_LETTER) and a.delivery_proof]
        parts = [_pdf("<h1>אישורי מסירה</h1>" + head + "<h2>מסירה בוואטסאפ (מרישומי המערכת)</h2>"
                      + common.html_table(["מסמך", "תאריך", "סטטוס"], rows)
                      + f"<h2>אישורים שהועלו</h2><p>מצורפים {len(proofs)} מסמכים שהעלתה הנציגות (דואר רשום).</p>",
                      "אישורי מסירה")]
        for index, doc in enumerate(proofs, start=1):
            data = files.get_storage().read(doc.file_path)
            pdf = _as_pdf(data, Path(doc.file_path).suffix, doc.title or "אישור מסירה")
            if pdf is not None:
                parts.append(pdf)
            else:
                content[f"12-delivery-proof-{index}{Path(doc.file_path).suffix.lower()}"] = data
        try:
            content["12-delivery-proof.pdf"] = merge_pdfs(parts)
        except Exception:  # noqa: BLE001 - a damaged upload must not block the file; add it next to the summary
            content["12-delivery-proof.pdf"] = parts[0]
            for index, part in enumerate(parts[1:], start=1):
                content[f"12-delivery-proof-{index}.pdf"] = part
            notes[12] = "מסמך שהועלה לא שולב בקובץ אחד ומצורף בנפרד"

    # 13 contact log
    log_rows = [[format_datetime(a.at), "מערכת", STAGE_HE.get(a.stage.value, a.stage.value)] for a in actions]
    for row in db.scalars(select(AuditLog).where(AuditLog.entity == "debt_cases", AuditLog.entity_id == case.id,
                                                 AuditLog.action.in_(["debt_contact", "payment_plan_approved",
                                                                      "payment_plan_broken", "warning_letter_approved"]))
                          .order_by(AuditLog.at, AuditLog.id)):
        data = row.after_json or {}
        if row.action == "debt_contact":
            log_rows.append([format_datetime(row.at), {"phone": "שיחת טלפון", "meeting": "פגישה"}.get(data.get("channel"), "פנייה אישית"),
                             str(data.get("note", ""))])
        else:
            label = {"payment_plan_approved": "אושר הסדר תשלומים", "payment_plan_broken": "הסדר התשלומים הופר",
                     "warning_letter_approved": "חבר נציגות אישר את מכתב ההתראה"}[row.action]
            log_rows.append([format_datetime(row.at), "נציגות", label])
    person_ids = [p.id for p in common.unit_people(db, unit.id)]
    if person_ids:
        inbound = db.execute(
            select(Message).join(Conversation, Conversation.id == Message.conversation_id)
            .where(Conversation.person_id.in_(person_ids), Message.direction == MessageDirection.IN,
                   Message.sent_at >= case.opened_at).order_by(Message.sent_at).limit(100)).scalars()
        for message in inbound:
            log_rows.append([format_datetime(message.sent_at), "וואטסאפ (הודעה שהתקבלה)", (message.body or "")[:300]])
    content["13-contact-log.pdf"] = _pdf("<h1>יומן הפניות</h1>" + head
                                         + common.html_table(["מועד", "ערוץ", "תמצית"], log_rows), "יומן הפניות")

    # 14 payment plan (only when there was one)
    if plans:
        parts = ["<h1>הסדר תשלומים</h1>" + head]
        for plan in plans:
            approver = db.get(Person, plan.approved_by_person_id) if plan.approved_by_person_id else None
            paid = debt.paid_since(db, unit.id, plan.created_at)
            rows = [[format_date(datetime.fromisoformat(str(i["due_date"]))), ils(int(i["amount_agorot"]))]
                    for i in plan.installments_json or []]
            parts.append(f"<h2>הסדר מיום {format_date(plan.created_at)}</h2>"
                         f"<p>אושר בידי: {escape(approver.full_name if approver else '')}. "
                         f"מצב ההסדר: {PLAN_STATUS_HE.get(plan.status, plan.status)}. "
                         f"שולם מאז אישור ההסדר: {ils(paid)} ₪.</p>"
                         + common.html_table(["מועד התשלום", "סכום (₪)"], rows))
        content["14-payment-plan.pdf"] = _pdf("".join(parts), "הסדר תשלומים")

    # 15 management agreement (optional)
    agreement = db.scalars(select(Agreement).where(Agreement.building_id == building.id,
                                                   Agreement.type == AgreementType.MANAGEMENT)
                           .order_by(Agreement.id.desc())).first()
    signed = _stored(agreement.file_path) if agreement is not None else None
    if signed and signed[:5] == b"%PDF-":
        content["15-management-agreement.pdf"] = signed
    elif agreement is not None:
        content["15-management-agreement.pdf"] = documents.render_pdf(
            db, "management-agreement", building.id, strict=False).pdf
        notes[15] = "נוסח ההסכם מהמערכת (העותק החתום לא נשמר כקובץ)"

    # 16 income and expenses for the period of the debt (optional)
    start = min((debt.anchor_date(i.charge) for i in items_due), default=to_local(case.opened_at).date() - timedelta(days=10))
    content["16-expenses-summary.pdf"] = ledger.ledger_pdf(db, building.id, start, today)

    # checks of the checklist's last section
    warning_ok = warning is not None
    result = ClaimFile(debt_case_id=case.id)
    result.checks = {
        "debt_matches_statement": total + not_due_total - credit == statement.balance_agorot,
        "debt_unpaid": total > 0,
        "warning_letter_approved_and_sent_to_owner": warning_ok and bool(owners),
        "fourteen_days_since_warning_letter": warning_ok and (today - to_local(warning.at).date()).days >= debt.WARNING_LETTER_DAYS_TO_PAY,
        "no_active_payment_plan": debt.active_plan(db, case.id) is None,
    }

    # items table, then 17 read-me and 1 index (they list what is and is not in the file)
    names = {17: "17-readme.txt", 1: "01-index.pdf"}
    for number, stem, title, rule in ITEMS:
        present_names = sorted(n for n in content if n.startswith(stem))
        mandatory = rule == "yes" or (rule == "if_plan" and bool(plans))
        if number == 7:
            mandatory = True
        present = bool(present_names) or number in names
        filename = (f"{stem}.pdf" if f"{stem}.pdf" in content else present_names[0]) if present_names else names.get(number, f"{stem}.pdf")
        note = notes.get(number, "")
        if not present and rule == "if_plan":
            note = "לא היה הסדר תשלומים"
        result.items.append(ClaimItem(number=number, filename=filename, title=title, mandatory=mandatory,
                                      present=present, note=note))

    def status(item: ClaimItem) -> str:
        if item.present:
            return "כלול" + (f" ({item.note})" if item.note else "")
        return "חסר: יש להשלים" if item.mandatory else (item.note or "לא נכלל")

    table_rows = [[str(i.number), f'<span dir="ltr">{i.filename}</span>', i.title, "כן" if i.mandatory else "לא", status(i)]
                  for i in result.items]
    missing_titles = [i.title for i in result.items if i.mandatory and not i.present]
    state = ("התיק שלם: כל מסמכי החובה כלולים." if not missing_titles
             else "התיק אינו שלם. חסרים: " + "; ".join(missing_titles) + ".")
    preamble = _preamble(db, case)
    details = _section(db, case, "פרטי התיק")
    to_complete = _section(db, case, "מה הנציגות צריכה להשלים")
    index_md = (f"{preamble}\n\n## פרטי התיק\n\n{details}\n\n## המסמכים שבתיק\n\n"
                + documents.md_table(["#", "שם הקובץ", "המסמך", "חובה", "מצב"], table_rows)
                + f"\n\n**{state}**\n")
    content["01-index.pdf"] = documents.markdown_to_pdf(index_md, title="תיק מסמכים: דף פתיחה")
    readme = (f"{preamble}\n\n== המסמכים שבתיק ==\n"
              + "\n".join(f"{i.number}. {i.filename}: {i.title} [{status(i)}]" for i in result.items)
              + f"\n\n{state}\n\n== מה הנציגות צריכה להשלים בעצמה לפני הגשה ==\n{to_complete}\n")
    readme = re.sub(r"(?m)^(?:#+|>)\s?", "", readme.replace("**", ""))        # plain text: no Markdown marks
    content["17-readme.txt"] = readme.encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(content):
            archive.writestr(name, content[name])
    result.zip_bytes = buffer.getvalue()
    result.filenames = sorted(content)
    if save:
        result.file_path = files.get_storage().save(
            files.building_key(building.id, "debt", f"claim-file-case-{case.id}-{today:%Y%m%d}.zip"), result.zip_bytes)
    audit.record(db, action="claim_file_built", entity="debt_cases", entity_id=case.id, building_id=building.id,
                 after={"file_path": result.file_path, "complete": result.complete, "missing": result.missing,
                        "checks": result.checks})
    return result
