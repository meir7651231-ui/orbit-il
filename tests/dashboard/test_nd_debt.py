"""The debtors page in the new design: the filing drawer shows the real case record only."""
import re
from datetime import timedelta

from sqlalchemy import select

from app.billing import debt
from app.core import models as m
from app.core.timeutil import format_date, local_today, to_local
from app.dashboard.routes_committee import action_delivery
from tests.dashboard.conftest import CHAIR_PHONE, HTML, flash_of, login, post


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
