"""The debtors page in the new design: the filing drawer shows the real case record only."""
import re
from datetime import timedelta

from sqlalchemy import select

from app.billing import debt
from app.core import models as m
from app.core.timeutil import format_date, local_today, to_local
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
