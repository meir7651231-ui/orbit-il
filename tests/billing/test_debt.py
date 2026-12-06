"""Criterion 8: an 80-day time simulation produces the ladder actions on days 10, 20,
30, 45, 60 and 75 exactly; full payment stops the ladder; a payment plan freezes it; the
day-60 letter is never sent without approved_by_person_id."""
from __future__ import annotations

import io
from datetime import date, datetime, time, timedelta

import pytest
from pypdf import PdfReader
from sqlalchemy import func, select

from app.adapters import factory
from app.billing import charges, common, debt, payments
from app.billing.common import BillingError
from app.core import documents, files, messaging, scheduler, timeutil, webhooks
from app.core import models as m
from tests.billing.conftest import FEE, make_billing_building, outbox_texts, unit_by_number, units_of
from tests.conftest import fresh, make_user

START = date(2027, 1, 1)                    # day 0: the 1st of the month that was not paid
S = m.DebtStage


def day_of(moment: datetime) -> int:
    return (timeutil.to_local(moment).date() - START).days


def day_of_date(day: date) -> int:
    return (day - START).days


def simulate(db, days, on_day=None, *, building=None, debtors=frozenset(), next_months: bool = True) -> None:
    """Run the real scheduled `debt_ladder` job once a day at 10:00, like the scheduler does.
    On the 25th the next month's charges are created, as in production (next_months=False:
    only the months that already exist), and every unit of `building` that is not in
    `debtors` pays the new month at once."""
    for day in days:
        today = START + timedelta(days=day)
        with timeutil.frozen_time(datetime.combine(today, time(10, 0))):
            if today.day == 25 and next_months:
                scheduler.run_scheduled("create_monthly_charges", timeutil.utcnow())
                fresh(db)
                for unit in (units_of(db, building) if building is not None else []):
                    if int(unit.number) not in debtors:
                        payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=FEE,
                                                method="bank_transfer", source="manual", send_receipt=False)
                db.commit()
            scheduler.run_scheduled("outbox_dispatch", timeutil.utcnow())      # in production: every minute
            scheduler.run_scheduled("debt_ladder", timeutil.utcnow())
            fresh(db)
            if on_day is not None:
                on_day(day)
                db.commit()


def actions_of(db, unit) -> list[tuple[int, str]]:
    rows = db.execute(select(m.DebtAction).join(m.DebtCase, m.DebtCase.id == m.DebtAction.debt_case_id)
                      .where(m.DebtCase.unit_id == unit.id).order_by(m.DebtAction.id)).scalars().all()
    return [(day_of(a.at), a.stage.value) for a in rows]


def case_of(db, unit) -> m.DebtCase:
    return db.scalars(select(m.DebtCase).where(m.DebtCase.unit_id == unit.id)).one()


def pdf_text(key: str) -> str:
    return " ".join(page.extract_text() for page in PdfReader(io.BytesIO(files.get_storage().read(key))).pages)


@pytest.fixture
def four(db):
    """Four units: 1 never pays, 2 and 3 are used per test, 4 is paid by a tenant. January is charged."""
    building = make_billing_building(db, units=4, start=date(2027, 1, 1))
    charges.create_monthly_charges(db, building.id, "2027-01")
    db.commit()
    return building


def pay_all_except(db, building, numbers: set[int], amount: int = FEE) -> None:
    """Units that are not part of the test pay on day 2, so only the chosen units are debtors."""
    with timeutil.frozen_time(datetime(2027, 1, 3, 12, 0)):
        for unit in units_of(db, building):
            if int(unit.number) not in numbers:
                payments.record_payment(db, building_id=building.id, unit_id=unit.id, amount_agorot=amount,
                                        method="bank_transfer", source="manual", send_receipt=False)
    db.commit()


def test_eighty_days_produce_the_actions_on_days_10_20_30_45_60_75_exactly(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)
    chair = common.committee_people(db, four.id, approvers=True)[0]
    owner = common.owners_of(db, unit.id)[0]
    seen: dict[int, list[str]] = {}

    def on_day(day: int) -> None:
        todays = [stage for d, stage in actions_of(db, unit) if d == day]
        if todays:
            seen[day] = todays
        if day == 60:                                   # the committee member approves the letter the same day
            letter = debt.last_action(db, case_of(db, unit).id, S.WARNING_LETTER)
            assert letter.approved_by_person_id is None
            assert not any("מכתב מנציגות הבניין" in t for t in outbox_texts(db, owner.phone_e164))   # not sent yet
            with timeutil.frozen_time(datetime(2027, 3, 2, 11, 0)):
                debt.approve_warning_letter(db, letter.id, chair.id)

    simulate(db, range(0, 81), on_day, building=four, debtors={2})

    assert seen == {10: ["reminder1"], 20: ["reminder2"], 30: ["notice"], 45: ["personal"],
                    60: ["warning_letter"], 75: ["claim_ready"]}
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice"), (45, "personal"),
                                    (60, "warning_letter"), (75, "claim_ready")]
    case = case_of(db, unit)
    assert case.stage == S.CLAIM_READY and day_of(case.opened_at) == 10
    # January, February and March are overdue by day 80 (22 March); April does not exist yet
    assert case.total_agorot == 3 * FEE
    # nobody else got a case
    assert db.scalar(select(func.count()).select_from(m.DebtCase)) == 1

    # what the debtor received, in order
    texts = outbox_texts(db, owner.phone_e164)
    reminders = [t for t in texts if "תזכורת קטנה מנציגות הבניין" in t]
    assert len(reminders) == 1 and "350 ₪" in reminders[0] and "ינואר 2027" in reminders[0] and "/mock/pay/" in reminders[0]
    assert sum("עדיין פתוח" in t for t in texts) == 1                      # reminder 2
    assert sum("הודעה רשמית מנציגות הבניין" in t for t in texts) == 1      # notice
    letters = [t for t in texts if "מצורף מכתב מנציגות הבניין" in t]
    assert len(letters) == 1 and "16.3.2027" in letters[0]                 # 2 March + 14 days
    # the committee was asked on day 45 and day 60, and told on day 75
    committee_texts = outbox_texts(db, chair.phone_e164)
    assert any("שיחה אישית" in t for t in committee_texts)
    assert any("לא יישלח בלי אישור" in t for t in committee_texts)
    assert any("ההחלטה אם להגיש תביעה" in t for t in committee_texts)

    # the PDFs come from the package 1 template and keep the lawyer-review mark
    actions = {a.stage: a for a in debt.case_actions(db, case.id)}
    notice_text = pdf_text(actions[S.NOTICE].document_file_path)
    letter_text = pdf_text(actions[S.WARNING_LETTER].document_file_path)
    for text in (notice_text, letter_text):
        assert "6580" in text or "214" in text or "350" in text
    assert "16.3.2027" in letter_text and "2.3.2027" in letter_text and "14" in letter_text
    assert "700" in letter_text                                            # January + February were due on 2 March
    assert actions[S.WARNING_LETTER].approved_by_person_id == chair.id
    assert actions[S.CLAIM_READY].document_file_path.endswith(".zip")
    for stage in (S.REMINDER1, S.REMINDER2, S.NOTICE, S.WARNING_LETTER):
        assert actions[stage].delivery_proof.startswith("whatsapp:outbox:")
    stored = files.get_storage().read(actions[S.REMINDER1].document_file_path).decode("utf-8")
    assert stored == reminders[0]                                          # the exact text is kept for the file


def test_letters_are_the_package_1_wording_with_the_draft_mark(db, four):
    """The PDF body is exactly the template section filled in; only the mark is added on top."""
    pay_all_except(db, four, {2})
    simulate(db, range(10, 31))
    unit = unit_by_number(db, four, 2)
    case = case_of(db, unit)
    action = debt.last_action(db, case.id, S.NOTICE)
    mark = debt.draft_mark()
    assert mark == "**טיוטה לבדיקת עורך דין.**"
    with timeutil.frozen_time(datetime(2027, 1, 31, 10, 0)):
        items = debt.overdue_items(db, unit.id, date(2027, 1, 31))
        expected, missing = documents.render_markdown(
            db, "debt-letters", four.id, section="notice", unit_id=unit.id, debt_case_id=case.id,
            debt_action_id=action.id, recipient="payer",
            extra={"payment_link": "LINK", "debt_table": debt.debt_table_markdown(items)})
    assert missing == []
    template = documents.pdf_body(documents.get_section("debt-letters", "notice"))
    # every sentence of the template that has no merge field appears unchanged in the rendered letter
    fixed_lines = [line for line in template.splitlines() if line.strip() and "{{" not in line]
    assert len(fixed_lines) >= 8
    for line in fixed_lines:
        assert line in expected
    text = pdf_text(action.document_file_path)
    assert len(text) > 600
    # the interest rule: no basis recorded, so no interest row and only statement amounts
    assert "ריבית" not in debt.debt_table_markdown(items)


def test_full_payment_stops_the_ladder(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)

    def on_day(day: int) -> None:
        if day == 25:
            with timeutil.frozen_time(datetime(2027, 1, 26, 12, 0)):
                payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=FEE,
                                        method="bank_transfer", source="manual")
                assert case_of(db, unit).stage == S.CLOSED            # closed at once, not on the next run

    simulate(db, range(0, 81), on_day, next_months=False)
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2")]      # nothing on days 30, 45, 60, 75
    case = case_of(db, unit)
    assert (case.stage, case.closed_reason, case.total_agorot) == (S.CLOSED, "paid", 0)
    assert db.scalar(select(func.count()).select_from(m.DebtCase)) == 1


def test_a_new_unpaid_month_after_a_closed_case_starts_its_own_count(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)

    def on_day(day: int) -> None:
        if day == 12:
            payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=FEE,
                                    method="bank_transfer", source="manual", send_receipt=False)

    simulate(db, range(0, 60), on_day, building=four, debtors={2})
    cases = db.scalars(select(m.DebtCase).where(m.DebtCase.unit_id == unit.id).order_by(m.DebtCase.id)).all()
    assert [(c.stage, c.closed_reason) for c in cases] == [(S.CLOSED, "paid"), (S.REMINDER2, None)]
    # February was not paid: day 10 and day 20 counted from 1 February (days 41 and 51 of the simulation)
    assert actions_of(db, unit) == [(10, "reminder1"), (41, "reminder1"), (51, "reminder2")]


def test_partial_payment_does_not_stop_the_ladder(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)

    def on_day(day: int) -> None:
        if day == 15:
            payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=10_000,
                                    method="bank_transfer", source="manual", send_receipt=False)

    simulate(db, range(0, 32), on_day, next_months=False)
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice")]
    assert case_of(db, unit).total_agorot == FEE - 10_000
    owner = common.owners_of(db, unit.id)[0]
    assert any("250 ₪" in t for t in outbox_texts(db, owner.phone_e164))     # the reminder asks for what is left


def test_payment_plan_freezes_the_ladder_and_a_kept_plan_closes_the_case(db, four):
    pay_all_except(db, four, {3})
    unit = unit_by_number(db, four, 3)
    chair = common.committee_people(db, four.id, approvers=True)[0]
    # this unit keeps paying its current months, so only January is in the plan
    schedule = {35: None, 50: 20_000, 70: 15_000}

    def on_day(day: int) -> None:
        today = START + timedelta(days=day)
        with timeutil.frozen_time(datetime.combine(today, time(12, 0))):
            if day == 35:
                case = case_of(db, unit)
                debt.create_payment_plan(db, case.id, [{"due_date": "2027-02-20", "amount_agorot": 20_000},
                                                       {"due_date": "2027-03-12", "amount_agorot": 15_000}], chair.id)
            elif schedule.get(day):
                payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=schedule[day],
                                        method="bank_transfer", source="manual", send_receipt=False)
            if today.day == 9 and today.month in (2, 3):            # the current month is paid on time
                payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=FEE,
                                        method="bank_transfer", source="manual", send_receipt=False)

    simulate(db, range(0, 81), on_day, building=four, debtors={3})
    # nothing after the plan was approved on day 35: days 45 and 60 passed while it was frozen
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice")]
    plan = db.scalars(select(m.PaymentPlan)).one()
    assert plan.approved_by_person_id == chair.id
    case = case_of(db, unit)
    assert case.stage == S.CLOSED and case.closed_reason == "paid" and plan.status in ("completed",)


def test_broken_payment_plan_unfreezes_the_ladder(db, four):
    pay_all_except(db, four, {3})
    unit = unit_by_number(db, four, 3)
    chair = common.committee_people(db, four.id, approvers=True)[0]

    def on_day(day: int) -> None:
        if day == 35:
            with timeutil.frozen_time(datetime(2027, 2, 5, 12, 0)):
                debt.create_payment_plan(db, case_of(db, unit).id, [
                    {"due_date": "2027-02-20", "amount_agorot": 20_000},
                    {"due_date": "2027-03-25", "amount_agorot": 15_000}], chair.id)
        if day in (40, 50):
            assert case_of(db, unit).frozen_until is not None

    simulate(db, range(0, 81), on_day, next_months=False)
    # the first instalment (20 February = day 50) was missed: on day 51 the plan is broken and the
    # ladder goes on with the step that was waiting (day 45), then keeps its spacing
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice"), (51, "personal"),
                                    (66, "warning_letter")]
    plan = db.scalars(select(m.PaymentPlan)).one()
    assert plan.status == "broken" and case_of(db, unit).frozen_until is None
    assert any("הסדר התשלומים" in t and "לא קוים" in t for t in outbox_texts(db, chair.phone_e164))


def test_payment_plan_rules(db, four):
    pay_all_except(db, four, {3})
    simulate(db, range(10, 12))
    unit = unit_by_number(db, four, 3)
    case = case_of(db, unit)
    chair = common.committee_people(db, four.id, approvers=True)[0]
    resident = common.owners_of(db, unit.id)[0]
    good = [{"due_date": "2027-01-20", "amount_agorot": 20_000}, {"due_date": "2027-02-20", "amount_agorot": 15_000}]
    with timeutil.frozen_time(datetime(2027, 1, 12, 12, 0)):
        for approver in (resident.id, None, 999_999):
            with pytest.raises(BillingError):                             # only a committee member may approve
                debt.create_payment_plan(db, case.id, good, approver)
        for bad in ([], [{"due_date": "2027-01-20", "amount_agorot": 100}],                 # does not add up
                    [{"due_date": "2027-01-05", "amount_agorot": FEE}],                     # in the past
                    [{"due_date": "2027-02-20", "amount_agorot": 15_000}, {"due_date": "2027-01-20", "amount_agorot": 20_000}],
                    [{"due_date": "x", "amount_agorot": FEE}], [{"amount_agorot": FEE}],
                    [{"due_date": "2027-01-20", "amount_agorot": 350.0}]):
            with pytest.raises(BillingError):
                debt.create_payment_plan(db, case.id, bad, chair.id)
        assert db.scalar(select(func.count()).select_from(m.PaymentPlan)) == 0
        plan = debt.create_payment_plan(db, case.id, good, chair.id)
        assert plan.status == "active" and case.frozen_until is not None
        with pytest.raises(BillingError):                                 # one active plan at a time
            debt.create_payment_plan(db, case.id, good, chair.id)


def test_warning_letter_is_never_sent_without_committee_approval(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)
    owner = common.owners_of(db, unit.id)[0]
    simulate(db, range(0, 81), building=four, debtors={2})                         # nobody approves anything
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice"), (45, "personal"),
                                    (60, "warning_letter")]            # prepared on day 60, and it stops there
    case = case_of(db, unit)
    letter = debt.last_action(db, case.id, S.WARNING_LETTER)
    assert letter.approved_by_person_id is None and letter.delivery_proof is None
    assert case.stage == S.WARNING_LETTER
    owner_rows = db.scalars(select(m.Outbox).where(m.Outbox.to_phone == owner.phone_e164)).all()
    assert not any("מכתב" in str(r.payload_json) and "התראה" in str(r.payload_json) for r in owner_rows
                   if r.created_at >= letter.at)
    assert not any("מצורף מכתב מנציגות הבניין" in t for t in outbox_texts(db, owner.phone_e164))
    assert not any("warning-letter" in str(r.payload_json.get("file_path", "")) for r in owner_rows)

    # who may approve
    other = make_billing_building(db, units=2, name="אחר 3")
    outsider = make_user(db, "committee", other, "ועד של בניין אחר")
    no_rights = m.Person(full_name="חבר בלי הרשאת אישור", phone_e164="+972521111111")
    db.add(no_rights)
    db.flush()
    db.add(m.CommitteeMember(building_id=four.id, person_id=no_rights.id, role=m.CommitteeRole.MEMBER, can_approve=False))
    db.commit()
    for person_id in (None, owner.id + 10_000, outsider.person_id, no_rights.id, owner.id):
        with pytest.raises(BillingError):
            debt.approve_warning_letter(db, letter.id, person_id)
    # a committee member who is the debtor cannot approve the letter about their own unit
    db.add(m.CommitteeMember(building_id=four.id, person_id=owner.id, role=m.CommitteeRole.MEMBER, can_approve=True))
    db.commit()
    with pytest.raises(BillingError, match="own unit"):
        debt.approve_warning_letter(db, letter.id, owner.id)
    fresh(db)
    assert debt.last_action(db, case.id, S.WARNING_LETTER).approved_by_person_id is None
    assert not any("מצורף מכתב מנציגות הבניין" in t for t in outbox_texts(db, owner.phone_e164))

    # an approval on day 85 dates the letter that day; the claim file waits 14 full days from then
    chair = common.committee_people(db, four.id, approvers=True)[0]
    with timeutil.frozen_time(datetime(2027, 3, 27, 11, 0)):               # day 85 (a Saturday: messages wait)
        approved = debt.approve_warning_letter(db, letter.id, chair.id)
        db.commit()
        assert approved.approved_by_person_id == chair.id and day_of(approved.at) == 85
    simulate(db, range(86, 102), next_months=False)
    assert actions_of(db, unit)[-1] == (100, "claim_ready")                # 85 + 15
    sent = [r for r in db.scalars(select(m.Outbox).where(m.Outbox.to_phone == owner.phone_e164))
            if "מצורף מכתב מנציגות הבניין" in str(r.payload_json)]
    assert len(sent) == 1 and "10.4.2027" in str(sent[0].payload_json)     # 27 March + 14 days
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "warning_letter_approved")) == 1


def test_tenant_payer_notice_also_goes_to_the_owner_and_the_letter_only_to_the_owner(db, four):
    pay_all_except(db, four, {4})
    unit = unit_by_number(db, four, 4)
    tenant = common.payers_of(db, unit.id)[0]
    owner = common.owners_of(db, unit.id)[0]
    chair = common.committee_people(db, four.id, approvers=True)[0]
    assert tenant.full_name == "עדי שחר" and owner.full_name == "אבי מזרחי"

    def on_day(day: int) -> None:
        if day == 60:
            with timeutil.frozen_time(datetime(2027, 3, 2, 11, 0)):
                debt.approve_warning_letter(db, debt.last_action(db, case_of(db, unit).id, S.WARNING_LETTER).id, chair.id)

    simulate(db, range(0, 62), on_day, building=four, debtors={4})
    tenant_texts, owner_texts = outbox_texts(db, tenant.phone_e164), outbox_texts(db, owner.phone_e164)
    assert sum("תזכורת קטנה" in t for t in tenant_texts) == 1 and not any("תזכורת קטנה" in t for t in owner_texts)
    assert sum("הודעה רשמית מנציגות הבניין" in t for t in tenant_texts) == 1          # day 30: both
    assert sum("הודעה רשמית מנציגות הבניין" in t for t in owner_texts) == 1
    assert "שלום עדי שחר" in next(t for t in tenant_texts if "הודעה רשמית" in t)
    assert "שלום אבי מזרחי" in next(t for t in owner_texts if "הודעה רשמית" in t)
    assert sum("מצורף מכתב מנציגות הבניין" in t for t in owner_texts) == 1            # day 60: the owner only
    assert not any("מצורף מכתב מנציגות הבניין" in t for t in tenant_texts)
    # nothing about this debt reached any other resident
    for number in (2, 3):
        for person in common.unit_people(db, unit_by_number(db, four, number).id):
            if person.id != chair.id:
                assert not any("פיגור" in t or "תזכורת" in t for t in outbox_texts(db, person.phone_e164))


def test_a_debt_found_late_is_not_rushed_through_the_ladder(db):
    """A building joins with an old debt (opening balance): the steps keep their spacing."""
    building = make_billing_building(db, units=2, start=date(2027, 1, 1))
    unit = units_of(db, building)[0]
    unit.opening_balance_agorot = 120_000
    charges.create_opening_balance_charges(db, building.id)
    db.commit()
    simulate(db, range(0, 45), next_months=False)
    assert actions_of(db, unit) == [(10, "reminder1"), (20, "reminder2"), (30, "notice")]
    assert case_of(db, unit).total_agorot == 120_000


def test_missed_job_days_do_not_bunch_the_steps(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)
    simulate(db, list(range(0, 12)) + list(range(33, 60)), next_months=False)        # the server was down on days 12-32
    assert actions_of(db, unit) == [(10, "reminder1"), (33, "reminder2"), (43, "notice"), (58, "personal")]


def test_interest_is_demanded_only_with_a_recorded_basis(db, four):
    pay_all_except(db, four, {2})
    unit = unit_by_number(db, four, 2)
    db.add(m.Charge(building_id=four.id, unit_id=unit.id, period="2027-01", type=m.ChargeType.INTEREST,
                    amount_agorot=1_500, due_date=date(2027, 1, 20), description="ריבית פיגורים"))
    db.commit()
    assert debt.overdue_total(db, unit.id, date(2027, 2, 1)) == FEE
    assert "ריבית" not in debt.debt_table_markdown(debt.overdue_items(db, unit.id, date(2027, 2, 1)))
    four.late_interest_basis = "החלטת אסיפה כללית מיום 1.12.2026"
    db.commit()
    assert debt.overdue_total(db, unit.id, date(2027, 2, 1)) == FEE + 1_500
    assert "ריבית והוצאות" in debt.debt_table_markdown(debt.overdue_items(db, unit.id, date(2027, 2, 1)))


def test_messages_respect_the_sending_window(db, four):
    """Day 30 is Sunday 31.1; day 29 would be Shabbat. Run the ladder on a Saturday: the
    action is recorded that day, the WhatsApp messages wait in the queue."""
    pay_all_except(db, four, {2})
    simulate(db, range(0, 10))
    with timeutil.frozen_time(datetime(2027, 1, 16, 10, 0)):               # Saturday, day 15: reminder 1 is overdue
        scheduler.run_scheduled("debt_ladder", timeutil.utcnow())
    fresh(db)
    unit = unit_by_number(db, four, 2)
    assert actions_of(db, unit) == [(15, "reminder1")]
    owner = common.owners_of(db, unit.id)[0]
    rows = db.scalars(select(m.Outbox).where(m.Outbox.to_phone == owner.phone_e164,
                                             m.Outbox.kind == m.OutboxKind.TEMPLATE)).all()
    assert len(rows) == 1 and rows[0].status == m.OutboxStatus.QUEUED
    assert timeutil.to_local(rows[0].not_before).strftime("%Y-%m-%d %H:%M") == "2027-01-17 08:00"


# ---- the claim file never rests on a warning letter that did not reach the owner -------------
def letter_row(db, letter: m.DebtAction) -> m.Outbox:
    """The owner's WhatsApp template message of an approved letter (the row its proof names)."""
    return debt.proof_outbox_rows(db, letter.delivery_proof)[0]


def to_the_letter(db, building, number: int = 2):
    """Run the ladder to day 60, where the letter is prepared and waits for approval."""
    pay_all_except(db, building, {number})
    unit = unit_by_number(db, building, number)
    simulate(db, range(0, 61), next_months=False)
    case = case_of(db, unit)
    chair = common.committee_people(db, building.id, approvers=True)[0]
    return unit, case, debt.last_action(db, case.id, S.WARNING_LETTER), chair


def approve_on_day_60(db, letter, chair) -> m.DebtAction:
    with timeutil.frozen_time(datetime(2027, 3, 2, 11, 0)):               # a Tuesday morning: messages leave at once
        approved = debt.approve_warning_letter(db, letter.id, chair.id)
        db.commit()
    return approved


def test_a_delivered_letter_lets_the_case_go_on_after_the_days_to_pay(db, four):
    unit, case, letter, chair = to_the_letter(db, four)
    assert debt.letter_hold(db, case) is None                              # not approved yet: nothing to explain
    approve_on_day_60(db, letter, chair)
    row = letter_row(db, letter)
    assert row.status == m.OutboxStatus.SENT and debt.letter_delivery(db, case, letter).state == "sent"
    webhooks.process_delivery_status(db, row.provider_message_id, "delivered")
    db.commit()
    delivery = debt.letter_delivery(db, case, letter)
    assert delivery.state == "confirmed" and delivery.delivered and day_of_date(delivery.left_on) == 60
    simulate(db, range(61, 75), next_months=False)
    assert case_of(db, unit).stage == S.WARNING_LETTER                     # day 74: the 14 days are not over
    simulate(db, range(75, 77), next_months=False)
    assert actions_of(db, unit)[-1] == (75, "claim_ready")
    assert db.scalar(select(func.count()).select_from(m.AuditLog)
                     .where(m.AuditLog.action == "warning_letter_undelivered")) == 0


def test_a_letter_whose_send_failed_holds_the_case_until_a_registered_mail_proof(db, four):
    unit, case, letter, chair = to_the_letter(db, four)
    provider = factory.get_messaging()
    provider.fail_next = 1                                                 # the owner's message fails; the rest goes out
    approve_on_day_60(db, letter, chair)
    row = letter_row(db, letter)
    assert row.status == m.OutboxStatus.QUEUED and row.attempts == 1       # the outbox will try again
    held = debt.letter_hold(db, case)
    assert held.state == "queued" and not held.delivered and "mock messaging failure" in held.error
    assert any("אושר, וממתין בתור לשליחה" in t for t in outbox_texts(db, chair.phone_e164))
    assert not any("אושר ונשלח" in t for t in outbox_texts(db, chair.phone_e164))

    def on_day(day: int) -> None:
        if day < 60 + messaging.MAX_ATTEMPTS:
            provider.fail_next = 1                                         # tomorrow's retry of that row fails too

    on_day(60)
    simulate(db, range(61, 81), on_day, next_months=False)
    fresh(db)
    assert letter_row(db, letter).status == m.OutboxStatus.FAILED
    assert actions_of(db, unit)[-1] == (60, "warning_letter")              # day 80: still no claim file
    case = case_of(db, unit)
    assert case.stage == S.WARNING_LETTER
    held = debt.letter_hold(db, case)
    assert held.state == "failed" and "mock messaging failure" in held.error
    # the committee was told once, the day the case would have moved on (day 75)
    told = [t for t in outbox_texts(db, chair.phone_e164) if "לא הגיע ליעדו" in t]
    assert len(told) == 1 and "שליחת המכתב בוואטסאפ נכשלה" in told[0] and "דואר רשום" in told[0]
    notes = db.scalars(select(m.AuditLog).where(m.AuditLog.action == "warning_letter_undelivered")).all()
    assert len(notes) == 1 and day_of(notes[0].at) == 75 and notes[0].after_json["state"] == "failed"

    # a proof for another unit, or one uploaded before the letter was approved, releases nothing
    other = unit_by_number(db, four, 3)
    for moment, doc_unit in ((datetime(2027, 3, 22, 9, 0), other), (datetime(2027, 2, 20, 9, 0), unit)):
        with timeutil.frozen_time(moment):
            db.add(m.Document(building_id=four.id, unit_id=doc_unit.id, doc_type=m.DocumentType.DELIVERY_PROOF,
                              file_path="x/proof.pdf", uploaded_at=timeutil.utcnow()))
            db.commit()
    simulate(db, range(81, 83), next_months=False)
    assert case_of(db, unit).stage == S.WARNING_LETTER
    # the committee sent it by registered mail and uploaded the delivery proof for the unit
    with timeutil.frozen_time(datetime(2027, 3, 24, 9, 0)):                # day 82, after that day's run
        db.add(m.Document(building_id=four.id, unit_id=unit.id, doc_type=m.DocumentType.DELIVERY_PROOF,
                          file_path="x/proof2.pdf", uploaded_at=timeutil.utcnow()))
        db.commit()
    assert debt.letter_hold(db, case_of(db, unit)) is None
    assert debt.letter_delivery(db, case_of(db, unit), letter).state == "registered"
    simulate(db, range(83, 85), next_months=False)
    assert actions_of(db, unit)[-1] == (83, "claim_ready")


def test_a_queued_letter_holds_the_case_and_the_days_to_pay_run_from_the_day_it_left(db, four):
    unit, case, letter, chair = to_the_letter(db, four)
    approve_on_day_60(db, letter, chair)
    row = letter_row(db, letter)
    # put the message back in the queue, as when it waits for a later sending time
    row.status, row.sent_at, row.provider_message_id = m.OutboxStatus.QUEUED, None, None
    row.not_before = timeutil.local_to_utc(START + timedelta(days=76), time(8, 0))     # a Thursday
    db.commit()
    held = debt.letter_hold(db, case)
    assert held.state == "queued" and held.not_before == row.not_before
    simulate(db, range(61, 76), next_months=False)
    assert actions_of(db, unit)[-1] == (60, "warning_letter") and case_of(db, unit).stage == S.WARNING_LETTER
    assert debt.letter_hold(db, case_of(db, unit)).state == "queued"
    simulate(db, range(76, 91), next_months=False)                         # day 76: the outbox sends it
    fresh(db)
    delivery = debt.letter_delivery(db, case_of(db, unit), letter)
    assert delivery.state == "sent" and day_of_date(delivery.left_on) == 76
    assert case_of(db, unit).stage == S.WARNING_LETTER                     # day 90 = 76 + 14: the owner still has time
    simulate(db, range(91, 93), next_months=False)
    assert actions_of(db, unit)[-1] == (91, "claim_ready")


def test_a_letter_whatsapp_reported_undelivered_holds_the_case_until_it_is_delivered(db, four):
    unit, case, letter, chair = to_the_letter(db, four)
    approve_on_day_60(db, letter, chair)
    row = letter_row(db, letter)
    webhooks.process_delivery_status(db, row.provider_message_id, "failed")
    db.commit()
    assert debt.letter_hold(db, case).state == "rejected"
    simulate(db, range(61, 81), next_months=False)
    assert actions_of(db, unit)[-1] == (60, "warning_letter") and case_of(db, unit).stage == S.WARNING_LETTER
    webhooks.process_delivery_status(db, row.provider_message_id, "delivered")     # it got through after all
    db.commit()
    assert debt.letter_hold(db, case_of(db, unit)) is None
    simulate(db, range(81, 83), next_months=False)
    assert actions_of(db, unit)[-1] == (81, "claim_ready")                 # it left on day 60: the days to pay are over


def test_a_letter_to_an_owner_without_a_phone_holds_the_case(db, four):
    unit, case, letter, chair = to_the_letter(db, four)
    owner = common.owners_of(db, unit.id)[0]
    owner.phone_e164 = None
    db.commit()
    approved = approve_on_day_60(db, letter, chair)
    assert approved.delivery_proof == "undeliverable:no_phone"
    assert debt.letter_hold(db, case).state == "no_phone"
    assert any("אושר אבל לא נשלח: לבעל הדירה אין מספר טלפון רשום" in t for t in outbox_texts(db, chair.phone_e164))
    simulate(db, range(61, 81), next_months=False)
    assert actions_of(db, unit)[-1] == (60, "warning_letter") and case_of(db, unit).stage == S.WARNING_LETTER
    db.add(m.Document(building_id=four.id, debt_case_id=case.id, doc_type=m.DocumentType.DELIVERY_PROOF,
                      file_path="x/p.pdf"))
    db.commit()
    assert debt.letter_hold(db, case_of(db, unit)) is None


def test_broken_plan_summary_says_what_was_missed(db, four):
    pay_all_except(db, four, {3})
    unit = unit_by_number(db, four, 3)
    chair = common.committee_people(db, four.id, approvers=True)[0]
    plan_rows = [{"due_date": "2027-02-20", "amount_agorot": 20_000}, {"due_date": "2027-03-25", "amount_agorot": 15_000}]

    def on_day(day: int) -> None:
        if day == 35:
            assert debt.broken_plan(db, case_of(db, unit).id) is None      # no plan at all
            with timeutil.frozen_time(datetime(2027, 2, 5, 12, 0)):
                debt.create_payment_plan(db, case_of(db, unit).id, plan_rows, chair.id)
        if day == 40:                                                      # 50 of the first 200 shekels came in
            with timeutil.frozen_time(datetime(2027, 2, 10, 12, 0)):
                payments.record_payment(db, building_id=four.id, unit_id=unit.id, amount_agorot=5_000,
                                        method="bank_transfer", source="manual", send_receipt=False)
        if day == 50:
            assert debt.broken_plan(db, case_of(db, unit).id) is None      # a plan that is kept is not a broken one

    simulate(db, range(0, 53), on_day, next_months=False)
    case = case_of(db, unit)
    broken = debt.broken_plan(db, case.id)
    assert broken.plan.status == "broken" and day_of_date(broken.broken_on) == 51
    assert (broken.required_agorot, broken.paid_agorot, broken.missing_agorot) == (20_000, 5_000, 15_000)
    assert [(i["due_date"], i["amount_agorot"], i["was_due"]) for i in broken.installments] == [
        (date(2027, 2, 20), 20_000, True), (date(2027, 3, 25), 15_000, False)]
    # a new plan replaces the broken one on the case
    with timeutil.frozen_time(datetime(2027, 2, 23, 12, 0)):
        debt.create_payment_plan(db, case.id, [{"due_date": "2027-03-10", "amount_agorot": 30_000}], chair.id)
        db.commit()
    assert debt.broken_plan(db, case.id) is None
