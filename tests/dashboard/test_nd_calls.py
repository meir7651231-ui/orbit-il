"""The service-calls screens in the new design: the planner data the handler adds, and that both
pages still carry every form and every state (they are read by people, so the text is the test)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from app.core import models as m
from app.core.timeutil import local_today, to_local
from app.dashboard.routes_committee import visit_planner
from tests.conftest import fresh, make_building
from tests.dashboard.conftest import ADMIN_PHONE, CHAIR_PHONE, login

HTML = {"accept": "text/html"}


def row(ticket_id: int, at: datetime | None) -> dict:
    return {"ticket_id": ticket_id, "scheduled_for": at, "summary": f"תקלה {ticket_id}", "status": "scheduled",
            "urgency": "normal", "vendor_name": None}


def test_visit_planner_groups_real_visits_by_local_day_and_always_shows_today():
    today = date(2026, 12, 6)                                            # a Sunday
    noon = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    days = visit_planner([row(1, noon + timedelta(days=1, hours=2)), row(2, None), row(3, noon + timedelta(days=1)),
                          row(4, noon - timedelta(days=2))], today)
    assert [d["date"] for d in days] == [date(2026, 12, 4), today, date(2026, 12, 7)]
    assert [(d["is_today"], d["past"]) for d in days] == [(False, True), (True, False), (False, False)]
    assert days[1]["visits"] == [] and days[1]["weekday"] == "ראשון" and days[0]["weekday"] == "שישי"
    assert [v["ticket_id"] for v in days[2]["visits"]] == [3, 1], "sorted by time; the unscheduled ticket is left out"
    assert days[2]["visits"][0]["time"] == f"{to_local(noon + timedelta(days=1)):%H:%M}"
    assert [d["is_today"] for d in visit_planner([], today)] == [True]


def test_the_wall_shows_one_note_per_open_ticket_the_real_visits_and_the_new_ticket_form(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    page = client.get(f"{base}/tickets", headers=HTML).text
    assert 'class="nd-calls"' in page
    open_ids = [t.id for t in db.scalars(select(m.Ticket).where(m.Ticket.building_id == demo.id,
                                                                m.Ticket.status.notin_(["closed", "cancelled"])))]
    assert open_ids and page.count('class="cl-note ') == len(open_ids)
    for ticket_id in open_ids:
        assert f'href="{base}/tickets/{ticket_id}" data-cl-pick="cl-order-{ticket_id}"' in page
        assert f'id="cl-order-{ticket_id}"' in page
    scheduled = db.scalar(select(m.Ticket).where(m.Ticket.building_id == demo.id, m.Ticket.scheduled_for.is_not(None)))
    assert page.count('class="cl-visit ') == 1 and f"{to_local(scheduled.scheduled_for):%H:%M}" in page
    assert f"{local_today().day}.{local_today().month}.{local_today().year}" in page
    assert "אין ביקורים שנקבעו להיום." in page and "נסגרו לאחרונה" in page
    assert f'<form method="post" action="{base}/tickets">' in page and 'name="description" required' in page
    for field in ("category", "urgency", "location", "unit_id", "estimate"):
        assert f'name="{field}"' in page
    assert "style=" not in page and "<style" not in page and "onclick" not in page, "the CSP allows no inline style or handler"


def test_an_empty_wall_and_the_full_work_order_with_its_actions(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    order = client.get(f"{base}/tickets/5", headers=HTML).text
    assert 'data-nd-calls="order"' in order and "הזמנת עבודה" in order and "ציר הזמן" in order and "הצעות מחיר" in order
    assert order.count(f'action="{base}/tickets/5/approve"') == 3 and f'action="{base}/tickets/5/reject"' in order
    assert f'action="{base}/tickets/5/cancel"' in order and "style=" not in order
    closed = client.get(f"{base}/tickets/1", headers=HTML).text
    assert "/cancel" not in closed and "נסגרה" in closed

    fresh(db)
    other = make_building(db, "בניין ריק", units=0)
    db.commit()
    login(client, ADMIN_PHONE)
    empty = client.get(f"/dashboard/{other.id}/tickets", headers=HTML)
    assert empty.status_code == 200
    assert "אין קריאות פתוחות." in empty.text and "עוד לא נסגרו קריאות." in empty.text
    assert "אין ביקורים שנקבעו להיום." in empty.text and 'class="cl-visit ' not in empty.text


def test_the_work_order_keeps_verification_rejection_and_the_emergency_log(client, db, demo):
    from app.dispatch import emergency, tickets

    base = f"/dashboard/{demo.id}"
    waiting = db.get(m.Ticket, 3)                                         # scheduled in the seed
    for status in ("in_progress", "done_by_vendor"):
        assert tickets.move(db, waiting, status, actor=f"vendor:{waiting.assigned_vendor_id}")
    urgent = tickets.create(db, demo.id, category="plumbing", description="הצפה בחניון, המים עולים", location="חניון",
                            urgency="emergency", reporter_person_id=waiting.reporter_person_id, source="whatsapp")
    state = emergency.start(db, urgent, {"kind": "flood"})
    db.commit()
    login(client, CHAIR_PHONE)

    verify = client.get(f"{base}/tickets/3", headers=HTML).text
    assert f'<form method="post" action="{base}/tickets/3/verify">' in verify and "אישור שהתקלה טופלה" in verify
    assert f'action="{base}/tickets/3/cancel"' in verify and 'name="reason" type="text" required' in verify

    log = client.get(f"{base}/tickets/{urgent.id}", headers=HTML).text
    assert "שיגור החירום" in log and log.count('data-label="ערוץ"') == len(state["dispatches"]) > 0
    assert "חירום" in log and "style=" not in log
    wall = client.get(f"{base}/tickets", headers=HTML).text
    assert f'id="cl-order-{urgent.id}"' in wall and '<em class="cl-stamp red">חירום</em>' in wall

    token = client.get(f"{base}/tickets/5", headers=HTML).text.split('name="csrf_token" value="')[1].split('"')[0]
    done = client.post(f"{base}/tickets/5/reject", data={"note": "יקר מדי", "csrf_token": token}, headers=HTML)
    rejected = done.text if done.status_code == 200 else client.get(done.headers["location"], headers=HTML).text
    assert "הבקשה נדחתה" in rejected and "יקר מדי" in rejected, "the reason is on the ticket's log"
    fresh(db)
    assert db.get(m.Ticket, 5).status.value == "escalated"


def test_the_dark_theme_keeps_the_paper_readable():
    from pathlib import Path

    css = (Path(__file__).resolve().parents[2] / "app/static/nd/calls.css").read_text(encoding="utf-8")
    dark = [line for line in css.splitlines() if "--lampC" in line and ("prefers-color-scheme:dark" in line or 'data-theme="dark"' in line)]
    assert len(dark) == 2, "both the system setting and the shell's switch"
    for line in dark:
        lamp = line.split("--lampC:#")[1][:6]
        assert min(int(lamp[i:i + 2], 16) for i in (0, 2, 4)) >= 0xB8, "the lamp multiplies the paper: darker than this and small text fails contrast"
        assert "--paper-mut:" in line and "--ink-2:" in line


# ---- the ticket's log: every event the system can write has a Hebrew name ---------------------
def written_event_types() -> set[str]:
    """Every event type the code can write to a ticket: the literal type of each add_event call in
    app/dispatch and app/agent, and every status (tickets.move writes the new status as the type)."""
    import ast
    from pathlib import Path

    app_dir = Path(__file__).resolve().parents[2] / "app"
    found = {status.value for status in m.TicketStatus}
    for path in [*sorted((app_dir / "dispatch").rglob("*.py")), *sorted((app_dir / "agent").rglob("*.py"))]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "add_event" and len(node.args) >= 3:
                arg = node.args[2]
            elif name == "_add_event" and len(node.args) >= 4:
                arg = node.args[3]
            else:
                continue
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.add(arg.value)
    return found


def is_hebrew(text: str) -> bool:
    return any("א" <= ch <= "ת" for ch in text) and not any("a" <= ch <= "z" for ch in text)


def test_every_event_type_has_a_hebrew_label_and_an_unknown_one_is_still_readable():
    from app.dashboard import web

    types = written_event_types()
    assert {"emergency_started", "emergency_declined", "eta", "voice_error", "notice_pending", "opened", "note_added",
            "detail_added", "comparison_pdf", "closed"} <= types, "the scan finds the calls in dispatch and in the agent"
    missing = sorted(t for t in types if t not in web.EVENT_HE)
    assert not missing, f"event types with no Hebrew label: {missing}"
    for type_ in types:
        assert is_hebrew(web.event_label(type_)), type_
    assert web.env.filters["event"]("emergency_started") == "התחיל שיגור חירום"
    for unknown in ("brand_new_event", "", None):
        label = web.env.filters["event"](unknown)
        assert label == web.EVENT_UNKNOWN_HE and is_hebrew(label) and "_" not in label


def test_the_log_of_an_emergency_ticket_shows_no_raw_event_name(client, db, demo):
    import re

    from app.dispatch import emergency, tickets

    reporter = db.get(m.Ticket, 3).reporter_person_id
    urgent = tickets.create(db, demo.id, category="plumbing", description="הצפה בחניון, המים עולים", location="חניון",
                            urgency="emergency", reporter_person_id=reporter, source="whatsapp")
    emergency.start(db, urgent, {"kind": "flood"})
    tickets.add_event(db, urgent, "something_from_the_future", {})
    db.commit()
    login(client, CHAIR_PHONE)
    log = client.get(f"/dashboard/{demo.id}/tickets/{urgent.id}", headers=HTML).text
    names = re.findall(r'<li><time class="num">[^<]*</time><b>([^<]*)</b>', log)
    assert "התחיל שיגור חירום" in names and "עדכון בקריאה" in names and len(names) >= 3
    assert not [name for name in names if re.search(r"[a-z_]{3,}", name)], names


def test_the_reason_of_an_event_is_text_or_the_hebrew_of_a_code_never_the_code(client, db, demo):
    import re

    from app.dashboard.routes_committee import EVENT_REASON_HE, event_reason
    from app.dispatch import tickets

    assert event_reason("טופל בידי דייר") == "טופל בידי דייר" and event_reason(None) == "" and event_reason("some_new_code") == ""
    for code in ("approval_rejected", "approval_timeout", "no_quotes", "vendor_declined", "vendor_silent", "sla", "timeout",
                 "emergency_unanswered", "emergency_no_on_call", "inactive", "no_phone", "shabbat_or_holiday"):
        assert is_hebrew(event_reason(code)), code
    assert all(is_hebrew(text) for text in EVENT_REASON_HE.values())

    base = f"/dashboard/{demo.id}"
    assert tickets.escalate(db, db.get(m.Ticket, 4), "a_code_nobody_named")
    db.commit()
    login(client, CHAIR_PHONE)
    client.post(f"{base}/tickets/5/reject", data={"note": "יקר מדי", "csrf_token": csrf_of(client, f"{base}/tickets/5")}, headers=HTML)
    rejected = client.get(f"{base}/tickets/5", headers=HTML).text
    assert "סיבה: הנציגות דחתה את הבקשה" in rejected and "approval_rejected" not in rejected
    unnamed = client.get(f"{base}/tickets/4", headers=HTML).text
    assert "a_code_nobody_named" not in unnamed and "סיבה:" not in unnamed
    for page_text in (rejected, unnamed):
        assert not re.search(r'class="cl-tnote">[^<]*[a-z]{3,}_[a-z]', page_text)


# ---- the notes carry the three dates the old list had -----------------------------------------
def test_each_note_shows_when_it_was_opened_its_visit_and_its_deadline(client, db, demo):
    from app.dashboard.web import fmt_date, fmt_datetime
    from app.dispatch import sla

    login(client, CHAIR_PHONE)
    page = client.get(f"/dashboard/{demo.id}/tickets", headers=HTML).text
    rows = sla.overview(db, demo.id)["tickets"]
    assert rows and any(r["scheduled_for"] for r in rows) and any(not r["scheduled_for"] for r in rows)
    for r in rows:
        note = page.split(f'data-cl-pick="cl-order-{r["ticket_id"]}">', 1)[1].split("</a>", 1)[0]
        assert f'<dt>נפתחה</dt><dd class="num">{fmt_date(r["opened_at"])}</dd>' in note
        assert f'<dt>יעד הטיפול</dt><dd class="num{" late" if r["overdue"] else ""}">{fmt_date(r["deadline"])}</dd>' in note
        assert (f'<dt>ביקור</dt><dd class="num">{fmt_datetime(r["scheduled_for"])}</dd>' in note) == bool(r["scheduled_for"])


# ---- a refused form comes back with its reason and with what was typed ------------------------
def csrf_of(client, path: str) -> str:
    return client.get(path, headers=HTML).text.split('name="csrf_token" value="')[1].split('"')[0]


def test_a_refused_new_ticket_keeps_everything_that_was_typed(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == demo.id))
    before = db.scalar(select(m.Ticket.id).order_by(m.Ticket.id.desc()))
    typed = {"category": "electric", "urgency": "urgent", "location": 'לובי "הכניסה" <b>', "unit_id": str(unit.id),
             "estimate": "לא יודע", "description": "מנורה מהבהבת ליד המעלית", "csrf_token": csrf_of(client, f"{base}/tickets")}
    refused = client.post(f"{base}/tickets", data=typed, headers=HTML)
    assert refused.status_code == 422 and 'class="nd-calls"' in refused.text
    assert '<p class="cl-err" role="alert" tabindex="-1" data-cl-error>' in refused.text
    assert '<option value="electric" selected>' in refused.text and '<option value="urgent" selected>' in refused.text
    assert f'<option value="{unit.id}" selected>' in refused.text and 'value="לא יודע"' in refused.text
    assert 'value="לובי &#34;הכניסה&#34; &lt;b&gt;"' in refused.text, "typed text comes back escaped"
    assert ">מנורה מהבהבת ליד המעלית</textarea>" in refused.text
    fresh(db)
    assert db.scalar(select(m.Ticket.id).order_by(m.Ticket.id.desc())) == before, "nothing was opened"

    short = client.post(f"{base}/tickets", data={**typed, "estimate": "", "description": "אור"}, headers=HTML)
    assert short.status_code == 422 and "צריך תיאור קצר של התקלה" in short.text and ">אור</textarea>" in short.text
    wrong = client.post(f"{base}/tickets", data={**typed, "category": "nonsense"}, headers=HTML)
    assert wrong.status_code == 422 and "הקטגוריה או הדחיפות אינן תקינות." in wrong.text

    opened = client.post(f"{base}/tickets", data={**typed, "estimate": "350"}, headers=HTML, follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"].startswith(f"{base}/tickets/")
    fresh(db)
    ticket = db.get(m.Ticket, int(opened.headers["location"].rsplit("/", 1)[1]))
    assert ticket.id > before and ticket.estimated_agorot == 35000 and ticket.urgency.value == "urgent"
    clean = client.get(f"{base}/tickets", headers=HTML).text
    assert "cl-err" not in clean and " selected>" not in clean


def test_a_refused_ticket_action_keeps_what_was_typed_and_changes_nothing(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    token = csrf_of(client, f"{base}/tickets/5")

    blank = client.post(f"{base}/tickets/5/cancel", data={"reason": "   ", "csrf_token": token}, headers=HTML)
    assert blank.status_code == 422 and "כדי לבטל קריאה צריך לכתוב סיבה." in blank.text
    assert blank.text.count("data-cl-error") == 1 and blank.text.index("data-cl-error") > blank.text.index('id="cancel-h"')

    assert db.get(m.Ticket, 1).status.value == "closed"                  # closed in the seed: nothing can be done to it
    for action, data in (("cancel", {"reason": "כבר לא צריך, תודה"}), ("reject", {"note": "יקר מדי לדעתי"}), ("verify", {})):
        again = client.post(f"{base}/tickets/1/{action}", data={**data, "csrf_token": token}, headers=HTML)
        assert again.status_code == 422 and 'data-nd-calls="order"' in again.text, action
    fresh(db)
    assert db.get(m.Ticket, 1).status.value == "closed" and db.get(m.Ticket, 5).status.value == "awaiting_approval"

    # the ticket moved on in another window: the note typed for the rejection comes back in its field, opened
    from app.dispatch import tickets

    waiting = db.get(m.Ticket, 3)                                         # scheduled in the seed: no approval is waiting
    assert tickets.stage(db, waiting).value == "scheduled"
    late = client.post(f"{base}/tickets/3/reject", data={"note": "יקר מדי <לדעתי>", "csrf_token": token}, headers=HTML)
    assert late.status_code == 422 and late.text.count("data-cl-error") == 1
    fresh(db)
    assert db.get(m.Ticket, 3).status.value == "scheduled"


# ---- the stylesheet: the frame rule, readable sizes, paper ------------------------------------
def test_the_stylesheet_follows_the_frame_rule_keeps_text_readable_and_prints_the_data():
    import re
    from pathlib import Path

    css = (Path(__file__).resolve().parents[2] / "app/static/nd/calls.css").read_text(encoding="utf-8")
    screen, paper = css.split("@media print{", 1)
    root = next(line for line in screen.splitlines() if "margin:0;max-width:none" in line)
    for rule in ("border:0", "border-radius:0", "box-shadow:none", "var(--nd-gutter", "var(--nd-top", "var(--nd-foot"):
        assert rule in root, rule
    assert not re.search(r"\.nd-calls\{[^}]*border-radius:(?!0)", screen), "the wall is no longer a rounded card"
    sizes = [float(size) for size in re.findall(r"font(?:-size)?:[^;}]*?(\d*\.?\d+)rem", screen)]
    assert sizes and min(sizes) >= .75, "smallest text is 12px"
    phone = screen.split("@media(max-width:720px){", 1)[1]
    stamp = re.search(r"\.nd-calls \.cl-stamp\{font-size:(\.\d+)rem", phone)
    assert stamp and float(stamp.group(1)) * 16 >= 13, "stamps on a phone are bigger than on the desk"
    for part in ("background:none!important", ".nd-calls .cl-fr", ".nd-calls form", "color:#000!important"):
        assert part in paper, part
    for block in re.findall(r"@media\s*\(prefers-color-scheme:\s*dark\)\{([^\n]*)", css):
        assert block.startswith(':root:not([data-theme="light"])'), "the shell's switch wins over the system setting"
