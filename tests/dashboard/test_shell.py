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


def test_the_doors_leave_every_file_link_alone():
    """A link to a file does not leave the page, so doors that closed over it would stand shut until
    the rescue timer. Every GET route that serves a file must be one the shell script recognises."""
    script = (REPO / "app" / "static" / "nd" / "shell.js").read_text(encoding="utf-8")
    endings = re.search(r"/\\/\(([a-z|]+)\)\$/i\.test\(url\.pathname\)", script)
    assert endings, "the list of file endings moved: update this test with it"
    assert r"/\.[a-z0-9]{2,5}$/i.test(url.pathname)" in script
    is_file = re.compile(rf"\.[a-z0-9]{{2,5}}$|/({endings.group(1)})$", re.I)
    served = []
    for module in sorted((REPO / "app" / "dashboard").glob("routes_*.py")):
        for handler in re.split(r"\n(?=@router\.)", module.read_text(encoding="utf-8"))[1:]:
            route = re.match(r'@router\.get\("([^"]+)"', handler)
            if route and ("file_response(" in handler or "bytes_response(" in handler):
                served.append(re.sub(r"\{[^}]+\}", "1", route.group(1).replace("{fmt}", "pdf")))
    assert len(served) >= 15, served
    assert [path for path in served if not is_file.search(path)] == []


def test_a_panel_navigation_that_fails_falls_back_to_a_plain_one_and_a_good_one_is_announced(client, demo):
    """HTMX drops an error answer to a boosted link, which left the panel buttons dead after the
    session expired. The script must go there the plain way, and after a good swap it moves the
    keyboard to the content and names the page in a live region."""
    page = client.get(login(client, CHAIR_PHONE), headers=HTML).text
    assert page.index("</main>") < page.index('<p class="sr-only" role="status" data-nd-live></p>') < page.index('<div class="nd-doors"')
    script = (REPO / "app" / "static" / "nd" / "shell.js").read_text(encoding="utf-8")
    assert "if (d.isError)" in script and "window.location.assign(href)" in script
    assert "d.xhr !== pending" in script, "only the navigation's own request may be held back or redirected"
    assert 'main.focus({ preventScroll: true })' in script and "live.textContent = document.title" in script
    # what the fallback then shows: the server's own answer for a signed-out person
    client.cookies.clear()
    signed_out = client.get(f"/dashboard/{demo.id}/tickets", headers=HTML)
    assert signed_out.status_code == 401 and 'action="/login"' in signed_out.text


def test_paper_is_printed_in_day_colours_whatever_the_theme():
    css = (REPO / "app" / "static" / "nd" / "shell.css").read_text(encoding="utf-8")
    printed = css[css.index("@media print {"):]
    assert ':root[data-theme="dark"] .nd-shell' in printed and "--ink: #1c1f24" in printed and "color-scheme: light" in printed
    assert css.rindex(':root[data-theme="dark"] .nd-shell {') < css.index("@media print {"), "the print rules must come last to win"
