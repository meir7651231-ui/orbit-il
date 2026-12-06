"""The dispatcher's desk (new design: chat) on /admin/handoff and /admin/handoff/{id}: the tape, the
machine and the phone show what the database holds, and every action of the old screens is still there."""
from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from app.core import models as m
from app.core import timeutil
from app.dashboard import routes_admin
from tests.billing.conftest import local, make_billing_building, unit_by_number
from tests.conftest import auth_headers, fresh, make_user
from tests.dashboard.conftest import HTML

NOW = local(2026, 12, 20, 11)


@pytest.fixture
def desk_world(db):
    """A building, an admin, a resident whose conversation waits for a human (two messages today) and
    another resident whom the assistant answered yesterday."""
    timeutil.set_clock(lambda: NOW)
    building = make_billing_building(db, units=6, start=date(2026, 9, 1))
    admin = make_user(db, "admin", None, "מנהל")
    waiting_person = unit_by_number(db, building, 4).unit_persons[0].person
    calm_person = unit_by_number(db, building, 2).unit_persons[0].person
    waiting = m.Conversation(person_id=waiting_person.id, phone_e164=waiting_person.phone_e164, building_id=building.id,
                             handoff_status="pending", last_inbound_at=NOW - timedelta(hours=1),
                             state_json={"handoff": {"opened_at": NOW.isoformat(), "reason": "resident_request",
                                                     "topic": "dispute", "summary": "מחלוקת על חיוב"}})
    calm = m.Conversation(person_id=calm_person.id, phone_e164=calm_person.phone_e164, building_id=building.id,
                          last_inbound_at=NOW - timedelta(days=1))
    db.add_all([waiting, calm])
    db.flush()
    yesterday = NOW - timedelta(days=1)
    db.add_all([
        m.Message(conversation_id=calm.id, direction="in", body="מתי מנקים את הלובי?", sent_at=yesterday),
        m.Message(conversation_id=calm.id, direction="out", body="הניקיון ביום שלישי. " + "פירוט ארוך " * 30, sent_at=yesterday),
        m.Message(conversation_id=waiting.id, direction="in", body="אני רוצה לדבר עם נציג", sent_at=NOW - timedelta(hours=1)),
        m.Message(conversation_id=waiting.id, direction="out", body="העברתי את הפנייה לנציג אנושי", sent_at=NOW - timedelta(hours=1)),
    ])
    db.commit()
    return {"building": building, "admin": admin, "waiting": waiting, "calm": calm,
            "waiting_person": waiting_person, "calm_person": calm_person,
            "headers": {**auth_headers(admin), **HTML}}


def lines(html: str) -> list[str]:
    return re.findall(r'<a class="ln[^"]*"[^>]*>.*?</a>', html, flags=re.S)


def test_desk_data_is_read_from_the_database(db, desk_world):
    from app.agent import handoff
    waiting, calm = desk_world["waiting"], desk_world["calm"]
    desk = routes_admin._desk(db, handoff.pending(db))
    assert [line["speaker"] for line in desk["tape"]] == ["in", "ai", "in", "ai"]            # oldest first
    assert [line["conversation_id"] for line in desk["tape"]] == [calm.id, calm.id, waiting.id, waiting.id]
    assert [line["waiting"] for line in desk["tape"]] == [False, False, False, True]         # the last line of the waiting one
    assert desk["tape"][0]["name"] == desk_world["calm_person"].full_name and desk["tape"][0]["unit"] == "2"
    assert desk["tape"][1]["text"].endswith("…") and len(desk["tape"][1]["text"]) == routes_admin.TAPE_BODY + 1
    assert [t["conversation_id"] for t in desk["waiting"]] == [waiting.id] and desk["taken"] == []
    assert desk["waiting"][0]["row"]["summary"] == "מחלוקת על חיוב" and desk["waiting"][0]["unit"] == "4"
    assert [t["conversation_id"] for t in desk["others"]] == [calm.id] and desk["others"][0]["last_speaker"] == "ai"
    assert desk["next_waiting"]["conversation_id"] == waiting.id
    assert (desk["messages_today"], desk["conversations_today"]) == (2, 1)                    # yesterday is not counted
    assert desk["clock"](NOW) == "11:00" and desk["clock"](NOW - timedelta(days=1)) == "19.12 11:00"
    assert desk["clock"](None) == "" and desk["now"] == "11:00"


def test_queue_page_prints_the_tape_the_machine_and_the_phone(client, db, desk_world):
    waiting, calm, headers = desk_world["waiting"], desk_world["calm"], desk_world["headers"]
    html = client.get("/admin/handoff", headers=headers).text
    assert 'class="nd-chat"' in html and 'style="' not in html and "<style" not in html and "<script>" not in html
    printed = lines(html)
    assert len(printed) == 4 and f'href="/admin/handoff/{calm.id}"' in printed[0]
    assert 'class="ln ai need"' in printed[3] and "העברתי את הפנייה לנציג אנושי" in printed[3] and "need" not in printed[2]
    assert "העוזר ← " in printed[1] and desk_world["calm_person"].full_name in printed[1]
    # the machine: red lamp, today's counter, and the big button takes the waiting conversation
    assert 'class="lamp red"' in html and 'data-count="2"' in html
    assert re.search(rf'<form method="post" action="/admin/handoff/{waiting.id}/take"><input type="hidden" name="[^"]+" value="[^"]*">'
                     r'<button class="take hot" type="submit">', html)
    # the phone: the waiting conversation with everything the old list showed, and the other conversation
    name = desk_world["waiting_person"].full_name
    assert name in html and "מחלוקת או סכסוך" in html and "הדייר ביקש נציג" in html and "מחלוקת על חיוב" in html
    assert "ממתינה למענה" in html and "העוזר: הניקיון ביום שלישי" in html
    assert 'data-stat="waiting">1<' in html and 'data-stat="taken">0<' in html and 'data-stat="today">1<' in html


def test_take_reply_and_resolve_change_what_the_desk_shows(client, db, desk_world):
    waiting, headers = desk_world["waiting"], desk_world["headers"]
    page = client.get(f"/admin/handoff/{waiting.id}", headers=headers).text
    assert 'data-nd-chat="chat"' in page and 'style="' not in page
    assert 'data-state="pending-open"' in page and 'data-status="pending"' in page
    for action in ("take", "reply", "resolve"):
        assert page.count(f'action="/admin/handoff/{waiting.id}/{action}"') == (2 if action == "take" else 1)   # take: machine + phone
    assert "מחלוקת או סכסוך" in page and "הדייר ביקש נציג" in page and "מחלוקת על חיוב" in page
    assert re.search(r'<div class="bb ai" data-mid="\d+">', page) and "העוזר האוטומטי עצר כאן" in page

    assert client.post(f"/admin/handoff/{waiting.id}/take", headers=headers, follow_redirects=False).status_code == 303
    page = client.get(f"/admin/handoff/{waiting.id}", headers=headers).text
    assert 'data-state="taken-open"' in page and f'action="/admin/handoff/{waiting.id}/take"' not in page
    assert 'class="lamp"' in page and '<button class="take" type="button" disabled>' in page and "בטיפול אנושי" in page

    assert client.post(f"/admin/handoff/{waiting.id}/reply", data={"text": "שלום, כאן יוסי"}, headers=headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    page = client.get(f"/admin/handoff/{waiting.id}", headers=headers).text
    assert re.search(r'<div class="bb me" data-mid="\d+">.*?שלום, כאן יוסי', page, flags=re.S)       # a human, not the assistant
    queue = client.get("/admin/handoff", headers=headers).text
    assert 'class="ln me"' in lines(queue)[-1] and "נציג ← " in lines(queue)[-1] and 'data-stat="taken">1<' in queue
    assert "נציג: שלום, כאן יוסי" not in queue and "מחלוקת על חיוב" in queue     # an open handoff shows its summary

    assert client.post(f"/admin/handoff/{waiting.id}/resolve", data={"note": "טופל"}, headers=headers,
                       follow_redirects=False).status_code == 303
    queue = client.get("/admin/handoff", headers=headers).text
    assert "אין פניות שממתינות." in queue and 'class="lamp"' in queue and "נציג: שלום, כאן יוסי" in queue
    page = client.get(f"/admin/handoff/{waiting.id}", headers=headers).text
    assert 'data-state="none-open"' in page and "/resolve" not in page and "/take" not in page and "/reply" in page
    assert "העוזר האוטומטי עונה בשיחה הזו" in page


def test_closed_whatsapp_window_and_empty_desk(client, db, desk_world):
    calm, headers = desk_world["calm"], desk_world["headers"]
    timeutil.set_clock(lambda: NOW + timedelta(hours=30))
    headers = {**auth_headers(desk_world["admin"]), **HTML}
    page = client.get(f"/admin/handoff/{calm.id}", headers=headers).text
    assert "אי אפשר לענות כאן" in page and "/reply" not in page and 'data-state="none-shut"' in page
    empty = m.Conversation(phone_e164="+972500009999")
    db.add(empty)
    db.commit()
    page = client.get(f"/admin/handoff/{empty.id}", headers=headers).text
    assert "אין הודעות בשיחה." in page and "מספר לא מוכר" in page
    for message in db.query(m.Message):
        db.delete(message)
    db.query(m.Conversation).update({"handoff_status": "none", "state_json": None})
    db.commit()
    queue = client.get("/admin/handoff", headers=headers).text
    assert "עוד לא נכתבה אף הודעה" in queue and "אין פניות שממתינות." in queue and lines(queue) == []
    assert 'data-count="0"' in queue and '<button class="take" type="button" disabled>' in queue


def test_the_assistant_repeating_a_human_sentence_is_still_the_assistant(client, db, desk_world):
    """A human answer is told apart by the text AND the time of its `handoff_reply` audit row."""
    waiting, headers = desk_world["waiting"], desk_world["headers"]
    assert client.post(f"/admin/handoff/{waiting.id}/reply", data={"text": "תודה, בטיפול"}, headers=headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    db.add(m.Message(conversation_id=waiting.id, direction="out", body="תודה, בטיפול", sent_at=NOW + timedelta(hours=3)))
    db.add(m.Message(conversation_id=waiting.id, direction="out", body=None, template_name="owner_alert", sent_at=NOW))
    db.commit()
    timeutil.set_clock(lambda: NOW + timedelta(hours=4))
    headers = {**auth_headers(desk_world["admin"]), **HTML}
    page = client.get(f"/admin/handoff/{waiting.id}", headers=headers).text
    bubbles = re.findall(r'<div class="bb([^"]*)" data-mid="\d+">.*?<span class="tx">(.*?)</span>', page, flags=re.S)
    assert [kind.strip() for kind, text in bubbles if text == "תודה, בטיפול"] == ["me", "ai"]
    assert bubbles[-1][0].strip() == "ai" and "owner_alert" in bubbles[-1][1]
    from app.agent import handoff
    assert [line["speaker"] for line in routes_admin._desk(db, handoff.pending(db))["tape"]][-3:] == ["human", "ai", "ai"]


def test_message_text_is_escaped_and_the_desk_stays_out_of_the_browser_history_cache(client, db, desk_world):
    waiting, headers = desk_world["waiting"], desk_world["headers"]
    nasty = '<script>alert(1)</script><img src=x onerror=alert(2)>'
    waiting.state_json = {"handoff": {**waiting.state_json["handoff"], "summary": nasty}}
    db.add(m.Message(conversation_id=waiting.id, direction="in", body=nasty, sent_at=NOW))
    db.commit()
    for path in ("/admin/handoff", f"/admin/handoff/{waiting.id}"):
        html = client.get(path, headers=headers).text
        assert "<script>alert" not in html and "<img src=x" not in html and "&lt;script&gt;alert(1)" in html, path
        # htmx keeps visited pages in localStorage; these pages hold other people's messages and phone numbers
        assert re.search(r'<div class="nd-chat" data-nd-chat="(list|chat)" hx-history="false">', html), path


def test_the_desk_is_for_the_admin_only(client, db, desk_world):
    waiting = desk_world["waiting"]
    committee = make_user(db, "committee", desk_world["building"], "ועד")
    db.commit()
    for path in ("/admin/handoff", f"/admin/handoff/{waiting.id}"):
        assert client.get(path, headers=HTML).status_code == 401
        response = client.get(path, headers={**auth_headers(committee), **HTML})
        assert response.status_code == 403 and "אני רוצה לדבר עם נציג" not in response.text


def _flash(client, response, headers) -> str:
    """The page (with its flash message) that the redirect of a POST leads to."""
    assert response.status_code == 303
    return client.get(response.headers["location"], headers=headers).text


def _handoff_audit(db, conversation_id: int) -> list[str]:
    rows = db.query(m.AuditLog).filter(m.AuditLog.entity == "conversations", m.AuditLog.entity_id == conversation_id)
    return [row.action for row in rows.order_by(m.AuditLog.id)]


def test_a_stale_take_does_not_silence_the_assistant_on_a_closed_handoff(client, db, desk_world):
    """The take button of a page printed before the hand-off was closed: refused, nothing changes."""
    waiting, headers = desk_world["waiting"], desk_world["headers"]
    assert client.post(f"/admin/handoff/{waiting.id}/resolve", data={"note": "טופל בטלפון"}, headers=headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    before = db.get(m.Conversation, waiting.id)
    state_before, audit_before = dict(before.state_json or {}), _handoff_audit(db, waiting.id)
    assert before.handoff_status.value == "none"

    response = client.post(f"/admin/handoff/{waiting.id}/take", headers=headers, follow_redirects=False)
    assert response.headers["location"].startswith(f"/admin/handoff/{waiting.id}")
    page = _flash(client, response, headers)
    assert "הפנייה הזאת כבר נסגרה" in page and "השיחה אצלך" not in page
    fresh(db)
    after = db.get(m.Conversation, waiting.id)
    assert after.handoff_status.value == "none" and dict(after.state_json or {}) == state_before   # the assistant still answers
    assert _handoff_audit(db, waiting.id) == audit_before and "handoff_taken" not in audit_before
    assert 'data-state="none-open"' in page and "העוזר האוטומטי עונה בשיחה הזו" in page


def test_take_on_a_conversation_that_never_had_a_handoff_is_refused(client, db, desk_world):
    calm, headers = desk_world["calm"], desk_world["headers"]
    page = _flash(client, client.post(f"/admin/handoff/{calm.id}/take", headers=headers, follow_redirects=False), headers)
    assert "לא נלקחה שיחה" in page
    fresh(db)
    assert db.get(m.Conversation, calm.id).handoff_status.value == "none" and _handoff_audit(db, calm.id) == []
    assert client.post("/admin/handoff/999999/take", headers=headers, follow_redirects=False).status_code == 404


def test_take_of_a_conversation_somebody_already_took_keeps_its_owner(client, db, desk_world):
    waiting, headers = desk_world["waiting"], desk_world["headers"]
    second = make_user(db, "admin", None, "מנהלת שנייה")
    db.commit()
    first_id, second_id = desk_world["admin"].person_id, second.person_id
    first_name = db.get(m.Person, first_id).full_name

    page = _flash(client, client.post(f"/admin/handoff/{waiting.id}/take", headers=headers, follow_redirects=False), headers)
    assert "השיחה אצלך" in page
    fresh(db)
    record = db.get(m.Conversation, waiting.id).state_json["handoff"]
    assert record["taken_by_person_id"] == first_id
    taken_at = record["taken_at"]

    # the other admin presses the button of an old page: told who holds it, and the record is not rewritten
    timeutil.set_clock(lambda: NOW + timedelta(minutes=5))
    second_headers = {**auth_headers(second), **HTML}
    page = _flash(client, client.post(f"/admin/handoff/{waiting.id}/take", headers=second_headers, follow_redirects=False),
                  second_headers)
    assert f"השיחה כבר נלקחה על ידי {first_name}" in page and "השיחה אצלך" not in page
    # the same admin pressing twice (a double click, a second tab) is not an error and changes nothing either
    headers = {**auth_headers(desk_world["admin"]), **HTML}
    page = _flash(client, client.post(f"/admin/handoff/{waiting.id}/take", headers=headers, follow_redirects=False), headers)
    assert "השיחה כבר אצלך." in page
    fresh(db)
    conversation = db.get(m.Conversation, waiting.id)
    record = conversation.state_json["handoff"]
    assert conversation.handoff_status.value == "taken"
    assert (record["taken_by_person_id"], record["taken_at"]) == (first_id, taken_at) and second_id != first_id
    assert _handoff_audit(db, waiting.id).count("handoff_taken") == 1
    # the hand-off can still be closed, and a take after that is the stale case above
    assert client.post(f"/admin/handoff/{waiting.id}/resolve", data={"note": ""}, headers=second_headers,
                       follow_redirects=False).status_code == 303
    fresh(db)
    assert db.get(m.Conversation, waiting.id).handoff_status.value == "none"


def test_one_mark_per_waiting_conversation_however_many_wait(client, db, desk_world):
    """Many conversations waiting: the tape marks one line of each (its last), never every line."""
    building, headers = desk_world["building"], desk_world["headers"]
    for number in (1, 3, 5, 6):
        person = unit_by_number(db, building, number).unit_persons[0].person
        conversation = m.Conversation(person_id=person.id, phone_e164=person.phone_e164, building_id=building.id,
                                      handoff_status="pending", last_inbound_at=NOW,
                                      state_json={"handoff": {"opened_at": NOW.isoformat(), "reason": "tool", "topic": "other"}})
        db.add(conversation)
        db.flush()
        for text in ("שלום", "יש לי בקשה חריגה", "אפשר לדבר עם מישהו?"):
            db.add(m.Message(conversation_id=conversation.id, direction="in", body=text, sent_at=NOW))
    db.commit()
    from app.agent import handoff
    desk = routes_admin._desk(db, handoff.pending(db))
    assert len(desk["waiting"]) == 5 and len(desk["tape"]) == 16
    marked = [line for line in desk["tape"] if line["waiting"]]
    assert len(marked) == 5 and len({line["conversation_id"] for line in marked}) == 5
    assert all(line["text"] in ("אפשר לדבר עם מישהו?", "העברתי את הפנייה לנציג אנושי") for line in marked)
    html = client.get("/admin/handoff", headers=headers).text
    assert len([line for line in lines(html) if " need" in line.split(">")[0]]) == 5 and html.count("(מחכה לאדם)") == 5
