"""The frame of every page in the new design (base.html): the elevator button panel in place of the
old menu, with the same destinations and the same "current page" rule, the doors, the day/night
switch, and the things that must stay: the skip link, the landmarks and the CSRF sign-out form."""
from __future__ import annotations

import re

from tests.conftest import REPO
from tests.dashboard.conftest import ADMIN_PHONE, CHAIR_PHONE, HTML, OWNER_PHONE, login

BUTTON = re.compile(r'<a class="nd-fb" href="([^"]+)"[^>]*?( aria-current="page")?>\s*<i aria-hidden="true">([^<]*)</i>'
                    r'<span class="nd-fb-name">([^<]+)</span>')


def nav_of(html: str) -> str:
    nav = re.search(r'<nav class="nd-floors" aria-label="תפריט ראשי" hx-boost="true">(.*?)</nav>', html, re.S)
    assert nav, "the button panel is missing"
    return nav.group(1)


def buttons(html: str) -> list[tuple[str, bool, str, str]]:
    """The whole panel: every destination (the side panel on wide screens, the sheet on phones)."""
    panel = re.search(r'<div class="nd-all" id="nd-all">(.*?)</div>', nav_of(html), re.S)
    assert panel, "the full panel is missing"
    return [(href, bool(current), mark, name) for href, current, mark, name in BUTTON.findall(panel.group(1))]


def bar(html: str) -> list[tuple[str, bool, str, str]]:
    """The phone bar: the main floors only."""
    quick = re.search(r'<ul class="nd-quick">(.*?)</ul>', nav_of(html), re.S)
    assert quick, "the phone bar is missing"
    return [(href, bool(current), mark, name) for href, current, mark, name in BUTTON.findall(quick.group(1)) if not href.startswith("#")]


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
    scripts = re.findall(r"<script[^>]*>", head)
    assert scripts[0] == '<script src="/static/nd/theme.js">', "the theme script comes first and blocks, so the theme is set before paint"
    assert all(" defer>" in tag for tag in scripts[1:]), "nothing else may hold the first paint back"
    assert '<script src="/static/nd/shell.js" defer>' in head
    assert "<script>" not in page and "style=" not in page and not re.search(r"\son[a-z]+=", page)
    theme = (REPO / "app" / "static" / "nd" / "theme.js").read_text(encoding="utf-8")
    assert 'setAttribute("data-theme"' in theme and "localStorage" in theme and "prefers-reduced-motion" in theme
    assert len(theme.encode()) < 2500, "the blocking script must stay tiny"
    script = (REPO / "app" / "static" / "nd" / "shell.js").read_text(encoding="utf-8")
    assert 'setAttribute("data-theme"' in script and "localStorage" in script and "prefers-reduced-motion" in script
    # the doors never hold a navigation or a form back: the only clicks the script takes for itself
    # are the key that opens the sheet of floors and the link that closes it
    held = [line.strip() for line in script.splitlines() if "preventDefault" in line]
    assert len(held) == 3 and all("sheet(" in line or "closer" in line for line in held), held
    assert "submit" not in script.replace("form submission", ""), "the doors have nothing to do with forms"
    for name in ("theme.js", "shell.js", "shell.css"):
        assert client.get(f"/static/nd/{name}").status_code == 200


def test_sign_in_and_error_pages_honour_the_day_night_choice(client, demo):
    """They carry no frame, so they load the tiny theme script themselves (external: the CSP allows no inline script)."""
    for page in (client.get("/login", headers=HTML), client.get("/dashboard/999/none", headers=HTML)):
        head = page.text[:page.text.index("</head>")]
        assert '<script src="/static/nd/theme.js"></script>' in head and "<script>" not in page.text


def test_the_doors_are_short_and_never_wait_for_show():
    """Closing runs while the request is on its way and opening runs over the page that is already
    there: together well under 400ms, and a slow server adds nothing."""
    script = (REPO / "app" / "static" / "nd" / "shell.js").read_text(encoding="utf-8")
    close, open_ = int(re.search(r"var CLOSE_MS = (\d+);", script).group(1)), int(re.search(r"var OPEN_MS = (\d+);", script).group(1))
    assert close + open_ <= 400 and "HOLD_MS" not in script
    css = (REPO / "app" / "static" / "nd" / "shell.css").read_text(encoding="utf-8")
    assert f"nd-shut-l .{close // 10}s ease-in var" in css and f"nd-shut-l .{open_ // 10}s ease-in reverse" in css, "the stylesheet and the script must agree"
    theme = (REPO / "app" / "static" / "nd" / "theme.js").read_text(encoding="utf-8")
    assert f"gone < {close}" in theme


def test_static_files_are_compressed_and_cached_and_pages_are_not(client, demo):
    css = client.get("/static/nd/shell.css", headers={"Accept-Encoding": "gzip"})
    assert css.headers["content-encoding"] == "gzip" and css.headers["cache-control"] == "public, max-age=300" and css.headers.get("etag")
    font = client.get("/static/nd/fonts/rubik-hebrew-500-normal.woff2", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in font.headers and font.headers["cache-control"] == "public, max-age=2592000"
    page = client.get(login(client, CHAIR_PHONE), headers={**HTML, "Accept-Encoding": "gzip"})
    assert "content-encoding" not in page.headers and page.headers["cache-control"] == "private, no-store"
    # one Heebo only: the variable font of app.css, not a second set of static weights
    fonts = (REPO / "app" / "static" / "nd" / "fonts.css").read_text(encoding="utf-8")
    assert not list((REPO / "app" / "static" / "nd" / "fonts").glob("heebo-*"))
    heebo = re.findall(r'@font-face\{font-family:"Heebo";[^}]*\}', fonts)
    assert len(heebo) == 1 and "nd-symbols.woff2" in heebo[0], "the only Heebo face here is the symbols face"


def test_the_symbols_of_the_screens_come_from_a_tiny_bundled_face_not_from_the_old_fallback_font():
    """An arrow or a check mark that no bundled face holds made the browser fetch the 690 kB DejaVu
    file (the last fallback of the old stylesheet) on every first visit."""
    nd = REPO / "app" / "static" / "nd"
    fonts = (nd / "fonts.css").read_text(encoding="utf-8")
    assert (nd / "fonts" / "nd-symbols.woff2").stat().st_size < 3000
    covered = {int(code, 16) for code in re.findall(r"U\+([0-9A-F]{4})", re.search(
        r'font-family:"Heebo";[^}]*unicode-range:([^}]*)\}', fonts).group(1))}
    used = set()
    for path in [*(REPO / "app" / "templates").rglob("*.html"), *nd.glob("*.js"), *nd.glob("*.css")]:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".css":
            text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        used |= {ord(ch) for ch in text if 0x2190 <= ord(ch) <= 0x27BF and ord(ch) != 0x2212}      # the minus sign is in the Latin faces
    assert used <= covered, [hex(code) for code in sorted(used - covered)]
    for family in ("Heebo", "Rubik", "IBM Plex Mono", "Cousine", "Frank Ruhl Libre"):
        assert re.search(f'font-family:"{family}";[^}}]*nd-symbols\\.woff2', fonts), family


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


def test_phone_bar_has_the_main_floors_and_a_key_to_all_the_others(client, demo):
    base = login(client, CHAIR_PHONE)
    page = client.get(base + "/units", headers=HTML).text
    quick = bar(page)
    assert [(href, name) for href, _, _, name in quick] == [
        (base, "מבט על"), (base + "/units", "דירות"), (base + "/debtors", "חייבים"), (base + "/tickets", "קריאות"), (base + "/bank", "בנק")]
    assert [name for _, current, _, name in quick if current] == ["דירות"]
    # the bar repeats marks of the full panel, so a floor has one number everywhere
    marks = {href: mark for href, _, mark, _ in buttons(page)}
    assert all(marks[href] == mark for href, _, mark, _ in quick)
    key = re.search(r'<li class="nd-more"><a class="nd-fb( nd-here)?" href="#nd-all" role="button" aria-expanded="false" aria-controls="nd-all"', page)
    assert key and not key.group(1), "the key opens the sheet (and, with no script, jumps to it); it is lit only when the page is one of the other floors"
    assert 'href="#main" data-nd-close' in page
    other = client.get(base + "/reports", headers=HTML).text
    assert not [1 for _, current, _, _ in bar(other) if current] and '<a class="nd-fb nd-here" href="#nd-all"' in other
    # an owner has one destination: no key, nothing hidden behind it
    client.cookies.clear()
    login(client, OWNER_PHONE)
    assert "data-nd-more" not in client.get("/owner", headers=HTML).text


def test_every_scene_fills_the_frame_and_the_frame_speaks_above_it(client, demo):
    """One rule for all pages: <main> has no width limit or padding of its own, the notices of the
    frame sit in their own strip, and the scene root is the last child of <main>."""
    css = (REPO / "app" / "static" / "nd" / "shell.css").read_text(encoding="utf-8")
    main = re.search(r"\.nd-shell \.nd-main \{([^}]*)\}", css).group(1)
    assert "max-width: none" in main and "padding: 0" in main
    for name in ("--nd-gutter", "--nd-top", "--nd-foot", "--nd-inset-start", "--nd-inset-bottom"):
        assert name in css
    base = login(client, CHAIR_PHONE)
    page = client.get(base + "/units", headers=HTML).text
    inside = page[page.index('<main id="main"'):page.index("</main>")]
    assert re.search(r'<main id="main" class="nd-main">\s*<div class="nd-notes">\s*<div class="notice warn" role="status"><strong>תזכורת: דף בנק', inside)
    assert re.search(r'</div>\s*</div>\s*<(div|section|article) class="nd-units', inside), "the scene follows the strip directly"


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
