"""The debtors page in the new design: the filing drawer shows the real case record only."""
import re
from datetime import datetime, time, timedelta

from sqlalchemy import select

from app.adapters import factory
from app.billing import debt
from app.billing.common import ils
from app.core import messaging
from app.core import models as m
from app.core.auth import CurrentUser
from app.core.timeutil import format_date, frozen_time, local_today, to_local, utcnow
from app.dashboard.routes_committee import action_delivery, case_view
from tests.conftest import fresh
from tests.dashboard.conftest import CHAIR_PHONE, HTML, csrf, flash_of, login, person_by_phone, post


def chair_user(db, demo) -> CurrentUser:
    person = person_by_phone(db, CHAIR_PHONE)
    user = db.scalar(select(m.User).where(m.User.person_id == person.id))
    return CurrentUser(user_id=user.id, person_id=person.id, role=user.role, full_name=person.full_name,
                       committee_building_ids={demo.id})


def debtors_page(client, demo) -> str:
    return client.get(f"/dashboard/{demo.id}/debtors", headers=HTML).text


def test_ladder_on_the_page_is_the_ladder_of_the_collection_logic(client, db, demo):
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    assert 'class="nd-debt"' in page
    stations = re.findall(r'<small>יום <span class="num">(\d+)</span></small></li>', page)
    cases = debt.open_cases(db, demo.id)
    assert cases and stations == [str(day) for day in debt.STAGE_DAYS.values()] * len(cases)
    assert f"נותן {debt.WARNING_LETTER_DAYS_TO_PAY} יום לתשלום" in page
    # the station the case stands at is the stage stored on the case
    case = cases[0]
    assert case.stage == m.DebtStage.WARNING_LETTER
    assert f'class="line at-{debt.LADDER.index(case.stage)}"' in page
    assert page.count('aria-current="step"') == len(cases)


def test_calendar_shows_the_real_days_and_the_day_the_count_started(client, db, demo):
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    case = debt.open_cases(db, demo.id)[0]
    since = to_local(case.opened_at).date() - timedelta(days=10)
    days = (local_today() - since).days
    assert f'<b class="num">{days}</b>' in page
    assert f'מאז <span class="num">{format_date(since)}</span>' in page


def test_one_envelope_per_real_action_with_its_date(client, db, demo):
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    case = debt.open_cases(db, demo.id)[0]
    actions = debt.case_actions(db, case.id)
    assert page.count('<li class="mail') == len(actions)
    for action in actions:
        if action.approved_by_person_id is None and action.stage == m.DebtStage.WARNING_LETTER:
            continue                                   # a draft carries no postmark
        if action_delivery(db, action) == "waiting":
            continue                                   # still in the outbox: no postmark yet (see below)
        assert f'<span class="num">{format_date(action.at)}</span>' in page


def test_no_demo_controls_and_nothing_inline(client, demo):
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    content = page[page.index('class="nd-debt"'):]
    assert "לתלוש יום" not in content and "שבוע קדימה" not in content and "הדגמה" not in content
    assert "<script" not in content and "<style" not in content
    assert not re.search(r'\sstyle="', content) and not re.search(r'\son[a-z]+="', content)


def test_letter_is_marked_approved_only_after_a_real_approval(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    action = db.scalar(select(m.DebtAction).where(m.DebtAction.stage == m.DebtStage.WARNING_LETTER))
    before = debtors_page(client, demo)
    assert f'data-letter="{action.id}">' in before and "data-approved" not in before
    assert f'action="{base}/debtors/letters/{action.id}/approve" data-approve="{action.id}"' in before
    assert flash_of(client, post(client, f"{base}/debtors/letters/{action.id}/approve")).startswith("good: המכתב אושר")
    after = debtors_page(client, demo)
    assert f'data-letter="{action.id}" data-approved>' in after and "data-approve=" not in after
    assert "ממתין לאישור" not in after


# ---- what the envelopes say about delivery is what the outbox really did ----------------------
def envelope_of(page: str, action_id_or_stage: str, nth: int = 0) -> str:
    """The <li class="mail"> of one envelope (by stage class), with its typed strip."""
    parts = page.split('<li class="mail')[1:]
    return [part.split("</li>")[0] for part in parts if f"st-{action_id_or_stage}" in part.split(">")[1]][nth]


def test_delivery_state_comes_from_the_proof_and_the_outbox_rows(db, demo):
    case = debt.open_cases(db, demo.id)[0]
    action = debt.case_actions(db, case.id)[0]
    rows = [m.Outbox(to_phone="+972500000099", kind=m.OutboxKind.TEXT, payload_json={"body": "x"}) for _ in range(2)]
    db.add_all(rows)
    db.flush()
    states = {}
    for proof, statuses in [("undeliverable:no_phone", None), (None, None), ("committee_list;", None), ("committee;", None),
                            ("whatsapp:delivered", None),
                            (f"whatsapp:outbox:{rows[0].id},{rows[1].id}", (m.OutboxStatus.QUEUED, m.OutboxStatus.SENT)),
                            (f"committee;whatsapp:outbox:{rows[0].id},{rows[1].id}", (m.OutboxStatus.SENT, m.OutboxStatus.SENT)),
                            (f"whatsapp:outbox:{rows[0].id},{rows[1].id} ", (m.OutboxStatus.SENT, m.OutboxStatus.FAILED)),
                            (f"whatsapp:outbox:{rows[0].id}", (m.OutboxStatus.FAILED, m.OutboxStatus.SENT))]:
        action.delivery_proof = proof
        for row, status in zip(rows, statuses or (), strict=False):
            row.status = status
        db.flush()
        states[(proof or "").split(":outbox")[0] + str([s.value for s in statuses or ()])] = action_delivery(db, action)
    assert list(states.values()) == ["none", "none", "none", "none", "recorded", "waiting", "sent", "partial", "failed"]


def test_envelope_never_claims_a_delivery_that_did_not_happen(client, db, demo):
    case = debt.open_cases(db, demo.id)[0]
    by_stage = {a.stage: a for a in debt.case_actions(db, case.id)}
    by_stage[m.DebtStage.REMINDER1].delivery_proof = "undeliverable:no_phone"
    by_stage[m.DebtStage.PERSONAL].delivery_proof = "committee_list;"
    row = m.Outbox(to_phone="+972500000098", kind=m.OutboxKind.TEXT, payload_json={"body": "x"}, status=m.OutboxStatus.FAILED)
    db.add(row)
    db.flush()
    by_stage[m.DebtStage.REMINDER2].delivery_proof = f"whatsapp:outbox:{row.id}"
    db.commit()
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    lost = envelope_of(page, "reminder1")
    assert "לא נשלח: אין מספר טלפון רשום" in lost and 'class="pm' not in lost and " lost" in lost
    assert format_date(by_stage[m.DebtStage.REMINDER1].at) not in lost.split('<p class="tag">')[0]
    failed = envelope_of(page, "reminder2")
    assert "השליחה נכשלה" in failed and 'class="pm' not in failed and "<small>לא נשלח</small>" in failed
    committee = envelope_of(page, "personal")
    assert "לא נשלחה הודעה לנציגות" in committee and "הודעת וואטסאפ לחברי הנציגות" not in committee
    assert 'class="pm' not in committee
    sent = envelope_of(page, "notice")                 # the seed's older proof names no outbox row
    assert 'class="pm' in sent and 'data-delivery="recorded"' in sent
    # queued in the outbox is not "sent" either
    row.status = m.OutboxStatus.QUEUED
    db.commit()
    waiting = envelope_of(debtors_page(client, demo), "reminder2")
    assert "ממתין בתור לשליחה" in waiting and 'class="pm' not in waiting and "בתור לשליחה</small>" in waiting


def test_approved_letter_to_an_owner_without_a_phone_is_not_shown_as_sent(client, db, demo):
    """The backend approves it (and stores undeliverable:no_phone); the page must say it did not leave,
    and must give the signing animation nothing to play on."""
    base = f"/dashboard/{demo.id}"
    action = db.scalar(select(m.DebtAction).where(m.DebtAction.stage == m.DebtStage.WARNING_LETTER))
    case = db.get(m.DebtCase, action.debt_case_id)
    for link in db.scalars(select(m.UnitPerson).where(m.UnitPerson.unit_id == case.unit_id, m.UnitPerson.role == m.UnitRole.OWNER)):
        link.person.phone_e164 = None
    db.commit()
    login(client, CHAIR_PHONE)
    post(client, f"{base}/debtors/letters/{action.id}/approve")
    db.expire_all()
    assert db.get(m.DebtAction, action.id).delivery_proof == "undeliverable:no_phone"
    letter = envelope_of(debtors_page(client, demo), "warning_letter")
    assert 'data-delivery="none"' in letter and "data-approved" in letter
    assert "המכתב אושר אבל לא נשלח" in letter and 'class="pm' not in letter


def test_no_approve_button_while_a_payment_plan_freezes_the_case(client, db, demo):
    """approve_warning_letter refuses a case with an active plan, so the page must not offer it."""
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    case = debt.open_cases(db, demo.id)[0]
    action = debt.last_action(db, case.id, m.DebtStage.WARNING_LETTER)
    assert f"letters/{action.id}/approve" in debtors_page(client, demo)
    first = (local_today() + timedelta(days=7)).isoformat()
    assert flash_of(client, post(client, f"{base}/debtors/{case.id}/plan", {"installments": "2", "first_date": first})).startswith("good:")
    page = debtors_page(client, demo)
    assert f"letters/{action.id}/approve" not in page and "data-approve=" not in page
    assert "אי אפשר לאשר את המכתב כל עוד הסדר התשלומים פעיל" in page
    assert f"debtors/actions/{action.id}/document" in page          # the draft can still be read
    assert flash_of(client, post(client, f"{base}/debtors/letters/{action.id}/approve", token_from=f"{base}/debtors")).startswith("bad:")


def test_formal_notice_envelope_names_the_owner_too_when_a_tenant_pays(client, db, demo):
    case = debt.open_cases(db, demo.id)[0]
    owner_link = db.scalar(select(m.UnitPerson).where(m.UnitPerson.unit_id == case.unit_id, m.UnitPerson.role == m.UnitRole.OWNER))
    owner_link.is_payer = False
    tenant = m.Person(full_name="שוכר לבדיקה", phone_e164="+972501239999")
    db.add(tenant)
    db.flush()
    db.add(m.UnitPerson(unit_id=case.unit_id, person_id=tenant.id, role=m.UnitRole.TENANT, is_payer=True))
    db.commit()
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    owner = owner_link.person.full_name
    window = lambda stage: envelope_of(page, stage).split('class="win">')[1].split("</span>")[0]  # noqa: E731
    assert "שוכר לבדיקה" in window("reminder1") and owner not in window("reminder1")
    assert "שוכר לבדיקה" in window("notice") and owner in window("notice")
    assert owner in window("warning_letter") and "שוכר לבדיקה" not in window("warning_letter")


def test_empty_drawer_keeps_its_message_and_the_real_first_day(client, db, demo):
    for case in debt.open_cases(db, demo.id):
        debt.close_case(db, case, "test")
    db.commit()
    login(client, CHAIR_PHONE)
    page = debtors_page(client, demo)
    assert "אין תיקי חוב פתוחים." in page and 'class="folder' not in page and 'class="tab ' not in page
    assert f"ביום ה-{debt.STAGE_DAYS[m.DebtStage.REMINDER1]} לפיגור" in page


# ---- the approval says what really happened to the letter, and a held case says why ------------
def pending_letter(db) -> tuple[m.DebtAction, m.DebtCase]:
    action = db.scalar(select(m.DebtAction).where(m.DebtAction.stage == m.DebtStage.WARNING_LETTER))
    return action, db.get(m.DebtCase, action.debt_case_id)


def sending_window(monkeypatch, *, is_open: bool) -> None:
    """Messages leave at once (open), or wait in the outbox until tomorrow (closed)."""
    monkeypatch.setattr(messaging, "next_allowed_send_time", lambda now: now if is_open else now + timedelta(days=1))


def test_approval_flash_says_sent_only_when_the_letter_left(client, db, demo, monkeypatch):
    base = f"/dashboard/{demo.id}"
    sending_window(monkeypatch, is_open=True)
    action, case = pending_letter(db)
    login(client, CHAIR_PHONE)
    flash = flash_of(client, post(client, f"{base}/debtors/letters/{action.id}/approve"))
    assert flash.startswith("good: המכתב אושר ונשלח לבעל הדירה בוואטסאפ.") and "דואר רשום" in flash
    fresh(db)
    assert debt.letter_delivery(db, case, db.get(m.DebtAction, action.id)).state == "sent"
    page = debtors_page(client, demo)
    assert "data-hold=" not in page and "התיק מוחזק" not in page
    assert case_view(db, chair_user(db, demo), case)["hold"] is None


def test_approval_flash_says_queued_and_the_case_explains_the_wait(client, db, demo, monkeypatch):
    base = f"/dashboard/{demo.id}"
    sending_window(monkeypatch, is_open=False)
    action, case = pending_letter(db)
    login(client, CHAIR_PHONE)
    flash = flash_of(client, post(client, f"{base}/debtors/letters/{action.id}/approve"))
    assert flash.startswith("good: המכתב אושר, אבל עוד לא נשלח:") and "ממתין בתור לשליחה" in flash
    assert "יישלח לא לפני" in flash and "ונשלח לבעל הדירה" not in flash
    page = debtors_page(client, demo)
    assert 'data-hold="queued"' in page and "התיק מוחזק בשלב מכתב ההתראה." in page
    assert "אין צורך לעשות דבר" in page and "המתנה לשליחת מכתב ההתראה" in page
    assert re.search(r'<li class="now block" aria-current="step">', page)          # the station shows the stop
    fresh(db)
    hold = case_view(db, chair_user(db, demo), case)["hold"]
    assert hold["state"] == "queued" and hold["waiting"] and "ממתין בתור" in hold["reason"]
    # once the outbox sends it, nothing holds the case and the page stops saying so
    monkeypatch.undo()
    fresh(db)
    for row in debt.proof_outbox_rows(db, db.get(m.DebtAction, action.id).delivery_proof):
        row.status, row.sent_at = m.OutboxStatus.SENT, row.created_at
    db.commit()
    assert "data-hold=" not in debtors_page(client, demo)


def test_approval_flash_says_not_sent_with_the_reason_and_the_case_says_what_to_do(client, db, demo, monkeypatch):
    base = f"/dashboard/{demo.id}"
    sending_window(monkeypatch, is_open=True)
    action, case = pending_letter(db)
    for link in db.scalars(select(m.UnitPerson).where(m.UnitPerson.unit_id == case.unit_id, m.UnitPerson.role == m.UnitRole.OWNER)):
        link.person.phone_e164 = None
    db.commit()
    login(client, CHAIR_PHONE)
    flash = flash_of(client, post(client, f"{base}/debtors/letters/{action.id}/approve"))
    assert flash.startswith("bad: המכתב אושר אבל לא נשלח לבעל הדירה: לבעל הדירה אין מספר טלפון רשום")
    assert "דואר רשום" in flash and "לא יתקדם" in flash
    page = debtors_page(client, demo)
    assert 'data-hold="no_phone"' in page and f'href="{base}/documents"' in page
    assert "מסירת מכתב ההתראה לבעל הדירה, בדואר רשום" in page                    # the next action
    assert f"אישור מסירה, דירה {db.get(m.Unit, case.unit_id).number}" in page
    fresh(db)
    # a registered-mail delivery proof uploaded for the unit releases the case
    db.add(m.Document(building_id=demo.id, unit_id=case.unit_id, doc_type=m.DocumentType.DELIVERY_PROOF, file_path="x/p.pdf"))
    db.commit()
    assert "data-hold=" not in debtors_page(client, demo)


def test_a_failed_send_is_explained_on_the_case_with_the_recorded_error(client, db, demo, monkeypatch):
    base = f"/dashboard/{demo.id}"
    sending_window(monkeypatch, is_open=True)
    action, case = pending_letter(db)
    login(client, CHAIR_PHONE)
    token = csrf(client, f"{base}/debtors")
    factory.get_messaging().fail_next = 1                                 # the owner's message fails on the first try
    response = client.post(f"{base}/debtors/letters/{action.id}/approve", data={"csrf_token": token}, follow_redirects=False)
    flash = flash_of(client, response)
    assert flash.startswith("good: המכתב אושר, אבל עוד לא נשלח:") and "ניסיון שליחה קודם נכשל" in flash
    fresh(db)
    row = debt.proof_outbox_rows(db, db.get(m.DebtAction, action.id).delivery_proof)[0]
    row.status = m.OutboxStatus.FAILED                                     # as after the last retry
    db.commit()
    page = debtors_page(client, demo)
    assert 'data-hold="failed"' in page and "שליחת המכתב בוואטסאפ נכשלה" in page
    assert "mock messaging failure" in page and "כדי להמשיך: שלחו את המכתב בדואר רשום" in page
    # WhatsApp reported non-delivery after a send that went through
    fresh(db)                      # the page view was committed by the app: start from what is stored now
    row = db.get(m.Outbox, row.id)
    row.status, row.delivery_status = m.OutboxStatus.SENT, "failed"
    db.commit()
    page = debtors_page(client, demo)
    assert 'data-hold="rejected"' in page and "וואטסאפ דיווח שהוא לא נמסר לבעל הדירה" in page
    assert "נשלח, אבל וואטסאפ דיווח שלא נמסר" in envelope_of(page, "warning_letter")


# ---- a payment plan that was not kept stays on the case, with what was missed -------------------
def test_broken_plan_is_shown_on_the_case_with_what_was_missed(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    case = debt.open_cases(db, demo.id)[0]
    user = chair_user(db, demo)
    assert case_view(db, user, case)["broken_plan"] is None
    first = local_today() + timedelta(days=7)
    assert flash_of(client, post(client, f"{base}/debtors/{case.id}/plan", {"installments": "2", "first_date": first.isoformat()})).startswith("good:")
    fresh(db)
    view = case_view(db, user, db.get(m.DebtCase, case.id))
    assert view["plan"] is not None and view["broken_plan"] is None       # a plan that is kept is not a broken one
    assert 'data-plan="broken"' not in debtors_page(client, demo)
    fresh(db)
    # the day after the first instalment nothing has come in: the daily run marks the plan broken
    with frozen_time(datetime.combine(first + timedelta(days=1), time(10, 0))):
        debt.advance_case(db, db.get(m.DebtCase, case.id), utcnow())
        db.commit()
    case = db.get(m.DebtCase, case.id)
    view = case_view(db, user, case)
    broken = view["broken_plan"]
    db.commit()
    assert view["plan"] is None and broken.plan.status == "broken" and broken.broken_on == first + timedelta(days=1)
    assert broken.paid_agorot == 0 and broken.missing_agorot == broken.required_agorot >= broken.installments[0]["amount_agorot"]
    assert [i["was_due"] for i in broken.installments] == [True, False]
    page = debtors_page(client, demo)
    slip = page.split('data-plan="broken"')[1].split("</div>")[0]
    assert f'הסדר התשלומים הופר ב-<span class="num">{format_date(broken.broken_on)}</span>' in slip
    assert f'חסרים <span class="num">{ils(broken.missing_agorot)} ₪</span>' in slip
    assert f'<li class="due"><span class="num">{format_date(first)}</span>' in slip and "מועדו עבר" in slip
    assert "הטיפול בחוב ממשיך מהשלב שבו נעצר" in slip
    assert f'action="{base}/debtors/{case.id}/plan"' in page              # a new plan can be made
    # a new plan takes its place
    again = (local_today() + timedelta(days=3)).isoformat()
    assert flash_of(client, post(client, f"{base}/debtors/{case.id}/plan", {"installments": "1", "first_date": again})).startswith("good:")
    assert 'data-plan="broken"' not in debtors_page(client, demo)


# ---- a refused sheet comes back from the server; nothing typed about a debtor is kept in the browser ----
def test_a_refused_contact_note_comes_back_open_with_the_reason(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    case = debt.open_cases(db, demo.id)[0]
    response = post(client, f"{base}/debtors/{case.id}/contact", {"note": "   ", "channel": "meeting"})
    assert response.status_code == 422 and 'class="nd-debt"' in response.text
    assert response.headers["cache-control"] == "private, no-store"
    page = response.text
    assert f'id="err-contact-{case.id}" role="alert">צריך לכתוב מה סוכם בשיחה.</p>' in page
    assert page.count('<details class="sheet" open>') == 1 and page.count('role="alert">צריך לכתוב') == 1
    assert '<option value="meeting" selected>' in page
    fresh(db)
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "debt_contact")) is None


def test_a_refused_payment_plan_comes_back_open_with_what_was_typed(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    case = debt.open_cases(db, demo.id)[0]
    for sent, reason in (({"installments": "40", "first_date": "2031-05-04"}, "מספר התשלומים צריך להיות בין 1 ל-24."),
                         ({"installments": "٣", "first_date": "2031-05-04"}, "מספר התשלומים צריך להיות בין 1 ל-24."),
                         ({"installments": "4", "first_date": "soon"}, "מועד התשלום הראשון אינו תקין.")):
        response = post(client, f"{base}/debtors/{case.id}/plan", sent)
        assert response.status_code == 422, sent
        page = response.text
        assert f'id="err-plan-{case.id}" role="alert">{reason}</p>' in page
        assert page.count('<details class="sheet" open>') == 1
        if sent["installments"].isascii():
            assert f'name="installments" type="number" min="1" max="24" value="{sent["installments"]}"' in page
    fresh(db)
    assert db.scalar(select(m.PaymentPlan).where(m.PaymentPlan.debt_case_id == case.id)) is None


def test_the_debt_script_keeps_no_form_field_in_the_browser():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "app" / "static" / "nd" / "debt.js").read_text(encoding="utf-8")
    assert "values" not in js and "f.value" not in js and "localStorage" not in js
    assert js.count("sessionStorage.setItem") == 1          # the open tab and the signed-letter mark: ids only
