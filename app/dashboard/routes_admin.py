"""The company owner's screens: /admin/...

Every route requires the admin role (the isolation test checks that a committee user
gets 403 on every /admin path). The owner sees every building; committee approvals
(quotes, expenses, warning letters, payment plans) are NOT available to the owner.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import handoff
from app.billing import bank_import, common, ledger
from app.core import api as core_api
from app.core import auth, importer, scheduler
from app.core import db as core_db
from app.core.auth import CurrentUser, require_admin
from app.core.config import get_settings
from app.core.db import get_db
from app.core.models import (
    AuditLog,
    Building,
    BuildingStatus,
    BuildingVendor,
    Conversation,
    HandoffStatus,
    Job,
    JobStatus,
    Lead,
    Message,
    MonthlyReport,
    Outbox,
    OutboxKind,
    OutboxStatus,
    Person,
    Unit,
    UnitPerson,
    User,
    Vendor,
)
from app.core.timeutil import local_to_utc, local_today, period_of, to_local, utcnow
from app.dashboard import alerts, reports, web
from app.dashboard.web import redirect, render
from app.dispatch import sla, vendor_quality

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
WHATSAPP_WINDOW = timedelta(hours=24)


def page(request: Request, template: str, user: CurrentUser, db: Session, **context) -> HTMLResponse:
    return render(request, template, user=user, section="admin", problems=alerts.problem_count(db),
                  handoffs=len(handoff.pending(db)), reviews=len(alerts.reports_awaiting_review(db)), **context)


# ---- all buildings ---------------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
def buildings(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    period = period_of(local_today())
    rows = []
    for building in db.scalars(select(Building).order_by(Building.name)):
        row = {"building": building}
        if building.status in (BuildingStatus.ACTIVE, BuildingStatus.OFFBOARDING):
            tickets = sla.overview(db, building.id)
            collection = ledger.collection_status(db, building.id, period)
            if collection.charged_agorot == 0:          # no charges yet this month: show the last charged month
                last = ledger.collection_status(db, building.id, common.shift_period(period, -1))
                collection = last if last.charged_agorot > 0 else collection
            row.update({
                "collection": collection,
                "bank_balance": ledger.reconcile(db, building.id).bank_balance_agorot,
                "tickets_open": tickets["open"], "tickets_overdue": tickets["overdue"],
                "escalated": tickets["by_status"].get("escalated", 0),
                "statement": alerts.statement_status(db, building.id),
                "unmatched": len(bank_import.unmatched_queue(db, building.id)),
                "blocked": len(alerts.blocked_reports(db, building.id)),
            })
        rows.append(row)
    return page(request, "admin/buildings.html", user, db, title="כל הבניינים", rows=rows, period=period)


@router.post("/buildings/import-file")
async def import_building_file(request: Request, file: UploadFile = File(...), user: CurrentUser = Depends(require_admin),
                               db: Session = Depends(get_db)) -> Response:
    """Plan 4.1 step 8: the Excel template; with even one error nothing is written and the
    errors are listed for correction (app.core.importer does the work)."""
    try:
        data = await core_api._read_upload(file, {".xlsx"})
    except HTTPException as exc:
        return redirect("/admin", err=f"{exc.detail}. יש להעלות את תבנית האקסל (קובץ xlsx).")
    result = importer.import_building(db, data)
    if result.ok:
        db.commit()
        return redirect(f"/dashboard/{result.building_id}",
                        ok=f"הבניין נקלט: {result.units_created} דירות, {result.persons_created} אנשים. הסטטוס: בקליטה.")
    db.rollback()
    return page(request, "admin/import_errors.html", user, db, title="שגיאות בקובץ הבניין", status=422,
                errors=[str(e) for e in result.errors], warnings=[str(w) for w in result.warnings])


# ---- handoff queue with a manual answer (plan 4.3) ---------------------------------------------
TAPE_LINES = 40         # messages printed on the dispatcher's tape
TAPE_BODY = 110         # characters of one message on the tape; the phone shows the whole message
RECENT_THREADS = 15     # conversations on the phone besides the open handoffs


def _message_text(message: Message) -> str:
    return message.body or ("[קובץ]" if message.media_path else f"[תבנית: {message.template_name or ''}]")


def _clock(value: datetime | str | None) -> str:
    """Time of day for a message of today, day and month before it for an older one (local time)."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return ""
    local = to_local(value)
    return f"{local:%H:%M}" if local.date() == local_today() else f"{local.day}.{local.month} {local:%H:%M}"


HUMAN_REPLY_SLACK = timedelta(minutes=2)   # the audit row and the message are written in the same request


def _human_replies(db: Session, conversation_ids: set[int]) -> dict[tuple[int, str], list[datetime]]:
    """(conversation id, text) -> when a human wrote that answer (audit action `handoff_reply`). `messages`
    has no sender column, so this is how an outgoing message is told apart from the assistant's."""
    out: dict[tuple[int, str], list[datetime]] = {}
    if not conversation_ids:
        return out
    rows = db.execute(select(AuditLog.entity_id, AuditLog.after_json, AuditLog.at).where(
        AuditLog.action == "handoff_reply", AuditLog.entity == "conversations", AuditLog.entity_id.in_(conversation_ids)))
    for entity_id, after, at in rows:
        out.setdefault((entity_id, (after or {}).get("text") or ""), []).append(at)
    return out


def _speaker(message: Message, human: dict[tuple[int, str], list[datetime]]) -> str:
    """Who wrote a message: 'in' (the person), 'human' (an answer from this screen) or 'ai' (the assistant).
    A human answer is an outgoing message with the text AND the time of a `handoff_reply` audit row, so the
    assistant repeating a sentence a human once wrote in the same conversation is still the assistant."""
    if message.direction.value == "in":
        return "in"
    times = human.get((message.conversation_id, (message.body or "")[:1000]))
    if not times or not message.body:
        return "ai"
    if message.sent_at is None:
        return "human"
    return "human" if any(at is None or abs(at - message.sent_at) <= HUMAN_REPLY_SLACK for at in times) else "ai"


def _unit_labels(db: Session, person_ids: set[int]) -> dict[int, str]:
    """person id -> the number of the unit the person is linked to today (the lowest-id link when several)."""
    if not person_ids:
        return {}
    rows = db.execute(select(UnitPerson.person_id, Unit.number).join(Unit, Unit.id == UnitPerson.unit_id)
                      .where(UnitPerson.person_id.in_(person_ids), UnitPerson.to_date.is_(None)).order_by(UnitPerson.id))
    out: dict[int, str] = {}
    for person_id, number in rows:
        out.setdefault(person_id, number)
    return out


def _desk(db: Session, rows: list[dict]) -> dict:
    """What the dispatcher's desk shows, all of it read from the database: the tape (the latest messages
    of every conversation), the conversations on the phone, and the counters on the machine."""
    latest = list(db.scalars(select(Message).order_by(Message.id.desc()).limit(TAPE_LINES)))[::-1]
    recent = db.execute(select(Message.conversation_id, func.max(Message.id).label("last"))
                        .group_by(Message.conversation_id).order_by(func.max(Message.id).desc())
                        .limit(RECENT_THREADS + len(rows))).all()
    open_ids = [row["conversation_id"] for row in rows]
    ids = {m.conversation_id for m in latest} | {cid for cid, _ in recent} | set(open_ids)
    conversations = {c.id: c for c in db.scalars(select(Conversation).where(Conversation.id.in_(ids)))} if ids else {}
    person_ids = {c.person_id for c in conversations.values() if c.person_id}
    people = {p.id: p for p in db.scalars(select(Person).where(Person.id.in_(person_ids)))} if person_ids else {}
    units = _unit_labels(db, person_ids)
    buildings = {b.id: b.name for b in db.scalars(select(Building))}
    human = _human_replies(db, ids)
    last_ids = dict(db.execute(select(Message.conversation_id, func.max(Message.id))
                               .where(Message.conversation_id.in_(ids)).group_by(Message.conversation_id)).all()) if ids else {}
    last_messages = ({m.id: m for m in db.scalars(select(Message).where(Message.id.in_(last_ids.values())))}
                     if last_ids else {})

    def who(conversation: Conversation | None) -> dict:
        person = people.get(conversation.person_id) if conversation and conversation.person_id else None
        return {"name": person.full_name if person else None, "phone": conversation.phone_e164 if conversation else None,
                "unit": units.get(person.id) if person else None,
                "building": buildings.get(conversation.building_id) if conversation else None,
                "status": conversation.handoff_status.value if conversation else "none"}

    marked = {last_ids[cid] for cid in open_ids if conversations[cid].handoff_status.value == "pending" and cid in last_ids}
    tape = []
    for message in latest:
        text = " ".join(_message_text(message).split())
        tape.append({"id": message.id, "conversation_id": message.conversation_id, "speaker": _speaker(message, human),
                     "sent_at": message.sent_at, "text": text[:TAPE_BODY] + ("…" if len(text) > TAPE_BODY else ""),
                     "waiting": message.id in marked, **who(conversations.get(message.conversation_id))})

    def thread(cid: int, row: dict | None = None) -> dict:
        last = last_messages.get(last_ids.get(cid))
        return {"conversation_id": cid, **who(conversations[cid]), "row": row,
                "last_id": last.id if last else None, "last_at": last.sent_at if last else None,
                "last_text": " ".join(_message_text(last).split())[:TAPE_BODY] if last else None,
                "last_speaker": _speaker(last, human) if last else None}

    waiting = [thread(row["conversation_id"], row) for row in rows if row["status"] == "pending"]
    taken = [thread(row["conversation_id"], row) for row in rows if row["status"] != "pending"]
    others = [thread(cid) for cid, _ in recent if cid not in open_ids][:RECENT_THREADS]
    day_start = local_to_utc(local_today())
    today = db.execute(select(func.count(Message.id), func.count(func.distinct(Message.conversation_id)))
                       .where(Message.sent_at >= day_start)).one()
    return {"tape": tape, "waiting": waiting, "taken": taken, "others": others, "next_waiting": waiting[0] if waiting else None,
            "messages_today": today[0], "conversations_today": today[1], "clock": _clock, "now": f"{to_local(utcnow()):%H:%M}"}


@router.get("/handoff", response_class=HTMLResponse)
def handoff_queue(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    rows = handoff.pending(db)
    names = {b.id: b.name for b in db.scalars(select(Building))}
    return page(request, "admin/handoff.html", user, db, title="פניות שממתינות לאדם", rows=rows, building_names=names,
                desk=_desk(db, rows))


def _conversation(db: Session, conversation_id: int) -> Conversation:
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="השיחה לא נמצאה")
    return conversation


@router.get("/handoff/{conversation_id}", response_class=HTMLResponse)
def handoff_conversation(request: Request, conversation_id: int, user: CurrentUser = Depends(require_admin),
                         db: Session = Depends(get_db)) -> HTMLResponse:
    conversation = _conversation(db, conversation_id)
    messages = list(db.scalars(select(Message).where(Message.conversation_id == conversation.id)
                               .order_by(Message.id.desc()).limit(40)))[::-1]
    person = db.get(Person, conversation.person_id) if conversation.person_id else None
    window_open = conversation.last_inbound_at is not None and utcnow() - conversation.last_inbound_at <= WHATSAPP_WINDOW
    human = _human_replies(db, {conversation.id})
    return page(request, "admin/conversation.html", user, db, title="שיחה", conversation=conversation, messages=messages,
                person=person, record=(conversation.state_json or {}).get("handoff") or {}, window_open=window_open,
                building=db.get(Building, conversation.building_id) if conversation.building_id else None,
                desk=_desk(db, handoff.pending(db)), speakers={m.id: _speaker(m, human) for m in messages},
                unit_label=_unit_labels(db, {person.id}).get(person.id) if person else None)


@router.post("/handoff/{conversation_id}/take")
def handoff_take(conversation_id: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    """Only a conversation that still waits can be taken. The button may be pressed on a page that is no longer
    true (another tab, another admin, the 20-second refresh not yet in): a hand-off that was closed in the
    meantime must not silence the assistant again, and one that somebody already took keeps its owner."""
    conversation = _conversation(db, conversation_id)
    target = f"/admin/handoff/{conversation_id}"
    if conversation.handoff_status == HandoffStatus.NONE:
        return redirect(target, err="הפנייה הזאת כבר נסגרה, והעוזר האוטומטי חזר לענות בשיחה. לא נלקחה שיחה.")
    if conversation.handoff_status == HandoffStatus.TAKEN:
        taken_by = ((conversation.state_json or {}).get("handoff") or {}).get("taken_by_person_id")
        if taken_by == user.person_id:
            return redirect(target, ok="השיחה כבר אצלך.")
        other = db.get(Person, taken_by) if taken_by else None
        who = f"על ידי {other.full_name}" if other else "על ידי נציג אחר"
        return redirect(target, err=f"השיחה כבר נלקחה {who}. היא נשארת בטיפולו.")
    handoff.take(db, conversation_id, user.person_id)
    db.commit()
    return redirect(target, ok="השיחה אצלך. העוזר האוטומטי לא יענה בה עד שתסומן כסגורה.")


@router.post("/handoff/{conversation_id}/reply")
def handoff_reply(conversation_id: int, text: str = Form(""), user: CurrentUser = Depends(require_admin),
                  db: Session = Depends(get_db)) -> Response:
    target = f"/admin/handoff/{conversation_id}"
    conversation = _conversation(db, conversation_id)
    if not text.strip():
        return redirect(target, err="אי אפשר לשלוח הודעה ריקה.")
    if conversation.last_inbound_at is None or utcnow() - conversation.last_inbound_at > WHATSAPP_WINDOW:
        return redirect(target, err="עברו יותר מ-24 שעות מההודעה האחרונה של הפונה, וואטסאפ אינו מאפשר תשובה חופשית. "
                                    "אפשר להתקשר אליו, או לחכות להודעה חדשה ממנו.")
    try:
        handoff.reply_as_human(db, conversation_id, user.person_id, text.strip()[:3000])
    except ValueError:
        db.rollback()
        return redirect(target, err="לשיחה הזאת אין מספר טלפון לשליחה.")
    db.commit()
    return redirect(target, ok="התשובה נשלחה.")


@router.post("/handoff/{conversation_id}/resolve")
def handoff_resolve(conversation_id: int, note: str = Form(""), user: CurrentUser = Depends(require_admin),
                    db: Session = Depends(get_db)) -> Response:
    _conversation(db, conversation_id)
    handoff.resolve(db, conversation_id, user.person_id, note.strip()[:1000])
    db.commit()
    return redirect("/admin/handoff", ok="הפנייה נסגרה. העוזר האוטומטי חוזר לענות בשיחה.")


# ---- leads -----------------------------------------------------------------------------------------
@router.get("/leads", response_class=HTMLResponse)
def leads(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    rows = list(db.scalars(select(Lead).order_by(Lead.id.desc())))
    return page(request, "admin/leads.html", user, db, title="לידים", rows=rows, statuses=list(web.LEAD_STATUS_HE))


@router.post("/leads/{lead_id}/status")
def lead_status(lead_id: int, status: str = Form(...), user: CurrentUser = Depends(require_admin),
                db: Session = Depends(get_db)) -> Response:
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="הליד לא נמצא")
    if status not in web.LEAD_STATUS_HE:
        return redirect("/admin/leads", err="הסטטוס אינו תקין.")
    lead.status = status
    db.commit()
    return redirect("/admin/leads", ok="הסטטוס עודכן.")


@router.post("/leads/{lead_id}/notes")
def lead_notes(lead_id: int, notes: str = Form(""), do_not_contact: str = Form(""),
               user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    """ADDITION (package 8): the owner's own notes on a lead (calls, source), and "do not contact"."""
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="הליד לא נמצא")
    lead.notes = notes.strip()[:4000] or None
    wants_quiet = do_not_contact == "1"
    if wants_quiet and lead.do_not_contact_at is None:
        lead.do_not_contact_at = utcnow()
    elif not wants_quiet:
        lead.do_not_contact_at = None
    db.commit()
    return redirect("/admin/leads", ok="נשמר.")


@router.post("/leads/{lead_id}/delete")
def lead_delete(lead_id: int, confirm: str = Form(""), user: CurrentUser = Depends(require_admin),
                db: Session = Depends(get_db)) -> Response:
    """ADDITION (package 8): a lead asked that his details be deleted (landing/privacy.html).
    The deletion cannot be undone, so the form sends `confirm=1` from its second step; without it nothing happens."""
    from app.dashboard import lifecycle

    if confirm != "1":
        if db.get(Lead, lead_id) is None:
            raise HTTPException(status_code=404, detail="הליד לא נמצא")
        return redirect("/admin/leads", err="הפרטים לא נמחקו: צריך לאשר את המחיקה.")
    if not lifecycle.delete_lead(db, lead_id, by=f"person:{user.person_id}"):
        raise HTTPException(status_code=404, detail="הליד לא נמצא")
    db.commit()
    return redirect("/admin/leads", ok="פרטי הליד נמחקו.")


@router.get("/leads/{lead_id}/quote.pdf")
def lead_quote(lead_id: int, db: Session = Depends(get_db)) -> Response:
    lead = db.get(Lead, lead_id)
    if lead is None or not lead.quote_pdf_path:
        raise HTTPException(status_code=404, detail="לליד הזה אין הצעת מחיר")
    return web.file_response(lead.quote_pdf_path, filename=f"hatzaat-mechir-{lead.id}.pdf", inline=True)


# ---- vendors across buildings ----------------------------------------------------------------------
@router.get("/vendors", response_class=HTMLResponse)
def vendors(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    names = {b.id: b.name for b in db.scalars(select(Building))}
    rows = []
    for vendor in db.scalars(select(Vendor).order_by(Vendor.trade, Vendor.name)):
        links = list(db.scalars(select(BuildingVendor).where(BuildingVendor.vendor_id == vendor.id)))
        rows.append({"vendor": vendor, "performance": vendor_quality.performance(db, vendor.id),
                     "buildings": [names.get(link.building_id, "") for link in links],
                     "on_call": any(link.is_on_call for link in links),
                     "missed": vendor_quality.consecutive_missed_calls(db, vendor.id)})
    return page(request, "admin/vendors.html", user, db, title="ספקים בכל הבניינים", rows=rows, today=local_today(),
                soon=local_today() + timedelta(days=30))


# ---- message and LLM costs per building (plan obstacle 18) ---------------------------------------------
@router.get("/costs", response_class=HTMLResponse)
def costs(request: Request, period: str | None = None, user: CurrentUser = Depends(require_admin),
          db: Session = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    current = period_of(local_today())
    if period is None or not common.PERIOD_RE.match(period):
        period = current
    start = local_to_utc(common.period_start(period))
    end = local_to_utc(common.period_end(period) + timedelta(days=1))
    names = {b.id: b.name for b in db.scalars(select(Building))}
    data: dict[int | None, dict] = {}

    def bucket(building_id: int | None) -> dict:
        return data.setdefault(building_id, {"templates": 0, "free_messages": 0, "documents": 0, "failed": 0, "llm_replies": 0})

    for row in db.scalars(select(Outbox).where(Outbox.created_at >= start, Outbox.created_at < end)):
        entry = bucket(row.building_id)
        if row.status == OutboxStatus.FAILED:
            entry["failed"] += 1
        if row.status != OutboxStatus.SENT:
            continue
        if row.kind == OutboxKind.TEMPLATE and row.proactive:
            entry["templates"] += 1
        elif row.kind == OutboxKind.DOCUMENT and row.proactive:
            entry["documents"] += 1
        else:
            entry["free_messages"] += 1
    replies = db.execute(select(AuditLog.building_id, func.count()).where(
        AuditLog.action == "agent_reply", AuditLog.at >= start, AuditLog.at < end).group_by(AuditLog.building_id)).all()
    for building_id, count in replies:
        bucket(building_id)["llm_replies"] = count
    rows = []
    for building_id, entry in data.items():
        messages_cost = (entry["templates"] + entry["documents"]) * settings.COST_PER_TEMPLATE_MESSAGE_AGOROT
        llm_cost = entry["llm_replies"] * settings.COST_PER_LLM_REPLY_AGOROT
        rows.append({**entry, "building_id": building_id, "name": names.get(building_id, "כללי (בלי בניין)"),
                     "messages_cost": messages_cost, "llm_cost": llm_cost,
                     "over": building_id is not None and messages_cost > settings.MESSAGE_COST_ALERT_AGOROT})
    rows.sort(key=lambda r: (r["building_id"] is None, r["name"]))
    return page(request, "admin/costs.html", user, db, title="עלויות הודעות ו-LLM", rows=rows, period=period,
                periods=[common.shift_period(current, -i) for i in range(6)], settings=settings)


# ---- failed jobs, blocked steps, stuck month closes ---------------------------------------------------------
@router.get("/jobs", response_class=HTMLResponse)
def jobs(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    names = {b.id: b.name for b in db.scalars(select(Building))}
    return page(request, "admin/jobs.html", user, db, title="שגיאות ומשימות", failed=alerts.failed_jobs(db),
                stuck=alerts.stuck_jobs(db), ladder=alerts.ladder_errors(db), blocked=alerts.blocked_reports(db),
                failed_messages=alerts.failed_messages(db), without_handler=alerts.jobs_without_handler(),
                last_runs=alerts.last_runs(db), building_names=names,
                scheduler_on=get_settings().SCHEDULER_ENABLED)


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    """Run a failed scheduled job again under the same run_key (scheduler.run_once with
    retry_failed). The job runs with the current time."""
    job = db.get(Job, job_id)
    if job is None or job.status != JobStatus.FAILED:
        return redirect("/admin/jobs", err="המשימה לא נמצאה, או שאינה במצב כישלון.")
    handler = scheduler.registered_jobs().get(job.name)
    if handler is None:
        return redirect("/admin/jobs", err="למשימה הזאת אין קוד להרצה חוזרת.")
    name, run_key = job.name, job.run_key
    db.rollback()                                   # release our read transaction before the job writes
    now = utcnow()

    def body() -> None:
        with core_db.session_scope() as session:
            handler(session, now)

    try:
        ran = scheduler.run_once(name, run_key, body, retry_failed=True)
    except Exception as exc:  # noqa: BLE001 - the failure is recorded in jobs.error by run_once
        return redirect("/admin/jobs", err=f"המשימה נכשלה שוב: {type(exc).__name__}. הפירוט מופיע בשורה שלה.")
    return redirect("/admin/jobs", ok="המשימה רצה שוב והסתיימה." if ran else "המשימה כבר רצה בינתיים.")


# ---- monthly reports waiting for the owner's review (plan 4.7 step 3) -----------------------------------------
@router.get("/reports", response_class=HTMLResponse)
def reports_review(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    names = {b.id: b.name for b in db.scalars(select(Building))}
    recent = list(db.scalars(select(MonthlyReport).order_by(MonthlyReport.period.desc(), MonthlyReport.id.desc()).limit(40)))
    return page(request, "admin/reports.html", user, db, title="דוחות חודשיים", waiting=alerts.reports_awaiting_review(db),
                recent=recent, building_names=names)


@router.post("/reports/{report_id}/send")
def report_send(report_id: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    try:
        reports.approve_and_send(db, report_id, user.person_id)
    except ValueError as exc:
        db.rollback()
        return redirect("/admin/reports", err=str(exc))
    db.commit()
    return redirect("/admin/reports", ok="הדוח אושר ונשלח לנציגות ולבעלי הדירות.")


# ---- dashboard users: deactivate, reactivate, end sessions ---------------------------------------------------------
@router.get("/users", response_class=HTMLResponse)
def users(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    rows = list(db.scalars(select(User).order_by(User.role, User.id)))
    return page(request, "admin/users.html", user, db, title="משתמשים", rows=rows)


def _other_user(db: Session, user_id: int, me: CurrentUser) -> User:
    row = db.get(User, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    if row.id == me.user_id:
        raise HTTPException(status_code=422, detail="אי אפשר לבצע את הפעולה הזאת על המשתמש שלך. ליציאה יש ללחוץ על \"יציאה\".")
    return row


@router.post("/users/{user_id}/deactivate")
def user_deactivate(user_id: int, confirm: str = Form(""), user: CurrentUser = Depends(require_admin),
                    db: Session = Depends(get_db)) -> Response:
    """The form sends `confirm=1` from its second step; without it nothing happens."""
    _other_user(db, user_id, user)
    if confirm != "1":
        return redirect("/admin/users", err="המשתמש לא הושבת: צריך לאשר את ההשבתה.")
    auth.set_user_active(db, user_id, False)
    db.commit()
    return redirect("/admin/users", ok="המשתמש הושבת, וכל הכניסות הפתוחות שלו נותקו.")


@router.post("/users/{user_id}/activate")
def user_activate(user_id: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    _other_user(db, user_id, user)
    auth.set_user_active(db, user_id, True)
    db.commit()
    return redirect("/admin/users", ok="המשתמש הופעל מחדש. כדי להיכנס הוא יצטרך קוד חדש.")


@router.post("/users/{user_id}/revoke")
def user_revoke(user_id: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> Response:
    _other_user(db, user_id, user)
    auth.revoke_sessions(db, user_id, reason="admin")
    db.commit()
    return redirect("/admin/users", ok="כל הכניסות הפתוחות של המשתמש נותקו.")
