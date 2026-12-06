"""The frame of every page in the new design (base.html): the elevator button panel in place of the
old menu, with the same destinations and the same "current page" rule, the doors, the day/night
switch, and the things that must stay: the skip link, the landmarks and the CSRF sign-out form."""
from __future__ import annotations

import re

from tests.conftest import REPO
from tests.dashboard.conftest import ADMIN_PHONE, CHAIR_PHONE, HTML, OWNER_PHONE, login

BUTTON = re.compile(r'<a class="nd-fb" href="([^"]+)"[^>]*?( aria-current="page")?>\s*<i aria-hidden="true">([^<]*)</i>'
                    r'<span class="nd-fb-name">([^<]+)</span>')


def buttons(html: str) -> list[tuple[str, bool, str, str]]:
    nav = re.search(r'<nav class="nd-floors" aria-label="תפריט ראשי" hx-boost="true">(.*?)</nav>', html, re.S)
    assert nav, "the button panel is missing"
    return [(href, bool(current), mark, name) for href, current, mark, name in BUTTON.findall(nav.group(1))]


def test_the_frame_keeps_the_skip_link_the_landmarks_and_the_sign_out_form(client, demo):
    home = login(client, CHAIR_PHONE)
    page = client.get(home, headers=HTML).text
    assert '<body class="nd-shell">' in page
    assert page.index('<a class="skip" href="#main">') < page.index("<header") < page.index("<nav") < page.index('<main id="main"')
    assert page.count("<header") == 1 and page.count("<main") == 1
    sign_out = re.search(r'<form method="post" action="/logout">(.*?)</form>', page, re.S)
    assert sign_out and 'name="csrf_token"' in sign_out.group(1) and 'type="submit"' in sign_out.group(1)
    assert f"{demo.name}, {demo.city}" in page and "דנה לוי" in page
    # the doors and the display are decoration: hidden from assistive technology, and they name the page that is open
    doors = re.search(r'<div class="nd-doors" aria-hidden="true">(.*?)</div>', page, re.S)
    assert doors and "מבט על" in doors.group(1) and "לובי" in doors.group(1)
    assert '<div class="nd-disp" aria-hidden="true"' in page
    # the switch is a real button, and it is hidden until the script that makes it work has run
    assert re.search(r'<button class="nd-sw" type="button" data-nd-theme aria-pressed="false" hidden>', page)


def test_the_theme_script_is_external_and_runs_before_the_first_paint(client, demo):
    page = client.get(login(client, CHAIR_PHONE), headers=HTML).text
    head = page[:page.index("</head>")]
    assert '<script src="/static/nd/shell.js"></script>' in head, "the shell script must block, so the theme is set before paint"
    assert "<script>" not in page and "style=" not in page and not re.search(r"\son[a-z]+=", page)
    script = (REPO / "app" / "static" / "nd" / "shell.js").read_text(encoding="utf-8")
    assert 'setAttribute("data-theme"' in script and "localStorage" in script and "prefers-reduced-motion" in script
    assert "preventDefault" not in script, "the doors never hold a navigation or a form back"
    assert "submit" not in script.replace("form submission", ""), "the doors have nothing to do with forms"
    assert client.get("/static/nd/shell.js").status_code == 200 and client.get("/static/nd/shell.css").status_code == 200


def test_committee_panel_has_every_destination_of_the_old_menu_and_lights_the_current_one(client, demo):
    base = login(client, CHAIR_PHONE)
    assert re.fullmatch(r"/dashboard/\d+", base)
    expected = [("", "מבט על"), ("/units", "דירות וכרטסת"), ("/billing", "חיובים ותשלומים"), ("/debtors", "חייבים"),
                ("/tickets", "קריאות שירות"), ("/expenses", "הוצאות וחשבוניות"), ("/payment-batches", "רשימת תשלומים"),
                ("/bank", "דף בנק"), ("/vendors", "ספקים"), ("/documents", "מסמכים"), ("/reports", "דוחות"),
                ("/export", "ייצוא מלא"), ("/setup", "ניהול הבניין")]
    found = buttons(client.get(base, headers=HTML).text)
    assert [(href, name) for href, _, _, name in found][:13] == [(base + tail, name) for tail, name in expected]
    assert [mark for _, _, mark, _ in found][:13] == ["ל"] + [str(n) for n in range(1, 13)]
    assert [name for _, current, _, name in found if current] == ["מבט על"]
    assert "/admin" not in [href for href, _, _, _ in found], "a committee member gets no button to the company screens"
    for tail, name in expected[1:]:
        page = client.get(base + tail, headers=HTML)
        assert page.status_code == 200, tail
        assert [n for _, current, _, n in buttons(page.text) if current] == [name], tail
    # a page below a destination keeps that destination lit; the overview is lit only on the overview itself
    unit = re.search(rf'href="({base}/units/\d+)"', client.get(base + "/units", headers=HTML).text).group(1)
    assert [n for _, current, _, n in buttons(client.get(unit, headers=HTML).text) if current] == ["דירות וכרטסת"]


def test_admin_panel_shows_the_waiting_counts_and_the_way_back_from_a_building(client, demo):
    assert login(client, ADMIN_PHONE) == "/admin"
    page = client.get("/admin", headers=HTML).text
    found = buttons(page)
    assert [(href, name) for href, _, _, name in found] == [
        ("/admin", "כל הבניינים"), ("/admin/handoff", "פניות שממתינות לאדם"), ("/admin/reports", "דוחות חודשיים"),
        ("/admin/jobs", "שגיאות ומשימות"), ("/admin/leads", "לידים"), ("/admin/vendors", "ספקים"),
        ("/admin/costs", "עלויות הודעות ו-LLM"), ("/admin/users", "משתמשים")]
    assert [name for _, current, _, name in found if current] == ["כל הבניינים"]
    handoff = re.search(r'href="/admin/handoff".*?</a>', page, re.S).group(0)
    assert re.search(r'<span class="count">\d+<span class="sr-only"> ממתינים</span></span>', handoff), "the seed leaves a handoff waiting"
    assert "לוח הבעלים" in page
    inside = buttons(client.get(f"/dashboard/{demo.id}", headers=HTML).text)
    assert inside[-1][0] == "/admin" and inside[-1][3] == "חזרה לכל הבניינים" and not inside[-1][1]


def test_owner_panel_has_the_one_destination_of_the_owner(client, demo):
    assert login(client, OWNER_PHONE) == "/owner"
    page = client.get("/owner", headers=HTML).text
    assert buttons(page) == [("/owner", True, "ל", "הדירה שלי והדוחות")]
    assert "אזור בעלי הדירות" in page
