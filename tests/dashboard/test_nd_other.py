"""The "other" area of the new design: sign-in, the error page, and its stylesheets.
What the independent review fixed, kept fixed: the two standalone pages load one small sheet, the error
page always explains itself in Hebrew (also on an unexpected failure), and no rule leaves the area."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.dashboard.conftest import HTML, hidden

ROOT = Path(__file__).resolve().parents[2]
ND = ROOT / "app" / "static" / "nd"
TEMPLATES = ROOT / "app" / "templates"
AREA_TEMPLATES = (["login.html", "error.html", "choose_building.html"]
                  + [f"owner/{p.name}" for p in sorted((TEMPLATES / "owner").glob("*.html"))]
                  + [f"setup/{p.name}" for p in sorted((TEMPLATES / "setup").glob("*.html"))]
                  + [f"admin/{p.name}" for p in sorted((TEMPLATES / "admin").glob("*.html"))
                     if p.name not in ("handoff.html", "conversation.html", "_chat_desk.html")])  # the chat area


def stylesheets(html: str) -> list[str]:
    return re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)


# The policy is `script-src 'self'`: a script FILE of the app is allowed, a script written into the page
# is not. The two standalone pages load the day/night script in <head> (it sets <html data-theme>).
EXTERNAL_SCRIPT = re.compile(r'<script src="/static/[\w./-]+\.js"(?: defer)?></script>')


def without_external_scripts(html: str) -> str:
    return EXTERNAL_SCRIPT.sub("", html)


# ---- sign-in is the gate: it must stay light and complete ---------------------------------------
def test_sign_in_loads_only_the_small_sheet_and_keeps_every_field(client):
    page = client.get("/login?next=/dashboard/7/setup", headers=HTML)
    assert page.status_code == 200
    assert stylesheets(page.text) == ["/static/app.css", "/static/nd/other-gate.css"], "no full other.css, no fonts.css"
    assert EXTERNAL_SCRIPT.findall(page.text) == ['<script src="/static/nd/theme.js"></script>'], "only the day/night script"
    assert "<script" not in without_external_scripts(page.text) and "style=" not in page.text
    assert page.text.index("/static/nd/theme.js") < page.text.index("</head>"), "before the first paint"
    assert (ND / "other-gate.css").stat().st_size < 30_000, "the sign-in sheet is render-blocking: keep it small"
    assert re.search(r'<input class="ltr" id="phone" name="phone" type="tel" inputmode="tel" autocomplete="tel"[^>]* required autofocus>', page.text)
    assert hidden(page.text, "next") == "/dashboard/7/setup" and hidden(page.text, "login_token")
    assert '<h1 id="lg-h">' in page.text and '<label for="phone">' in page.text and 'action="/login"' in page.text

    token = hidden(page.text, "login_token")
    code = client.post("/login", data={"phone": "050-9999999", "login_token": token, "next": "/dashboard/7/setup"}, headers=HTML)
    assert re.search(r'<input class="code-input" id="code" name="code" type="text" inputmode="numeric" pattern="\[0-9 \]\*" '
                     r'maxlength="8" autocomplete="one-time-code" required autofocus>', code.text)
    assert 'action="/login/verify"' in code.text and hidden(code.text, "phone") == "050-9999999"
    assert hidden(code.text, "next") == "/dashboard/7/setup" and 'href="/login?next=/dashboard/7/setup"' in code.text
    assert 'role="status"' in code.text and '<label for="code">' in code.text

    wrong = client.post("/login", data={"phone": "abc", "login_token": token}, headers=HTML)
    assert wrong.status_code == 422 and 'class="notice bad" role="alert"' in wrong.text and 'value="abc"' in wrong.text


def test_the_sign_in_sheet_carries_everything_the_two_pages_use():
    gate = (ND / "other-gate.css").read_text(encoding="utf-8")
    for needed in ("--o-amber", ".nd-other--login .lg-ic", ".nd-other--error .er-sign", ".nd-other .btn{", ".nd-other .o-floor",
                   "prefers-reduced-motion", ':root[data-theme="dark"] .nd-other{', "prefers-color-scheme:dark", ":focus-visible"):
        assert needed in gate, needed
    full = (ND / "other.css").read_text(encoding="utf-8")
    assert ".nd-other--login" not in full and ".nd-other--error" not in full, "sign-in and error rules live in other-gate.css only"
    for url in re.findall(r'url\("(fonts/[^"]+)"\)', gate):
        assert (ND / url).is_file(), url


# ---- nothing leaves the area ---------------------------------------------------------------------
def selectors(css: str) -> list[str]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    css = re.sub(r"@keyframes\s+[\w-]+\s*\{(?:[^{}]*\{[^}]*\})*[^}]*\}", "", css)
    found = []
    for prelude in re.findall(r"([^{}]+)\{", css):
        prelude = prelude.strip()
        if not prelude or prelude.startswith("@"):
            continue
        found.extend(part.strip() for part in re.split(r",(?![^()]*\))", prelude))
    return found


def test_every_rule_of_the_area_is_scoped_under_nd_other():
    for name in ("other.css", "other-gate.css"):
        css = (ND / name).read_text(encoding="utf-8")
        assert "@import" not in css
        outside = [u for u in re.findall(r"url\(\s*[\"']?([^\"')]{0,24})", css) if not u.startswith(("data:image/svg+xml,", "fonts/", "%23"))]
        assert not outside, f"{name}: only data: images and the bundled fonts, got {outside[:3]}"
        rules = selectors(css)
        assert len(rules) > 50
        # a rule either starts at .nd-other (optionally under the day/night attribute of <html>), or it is the
        # day/night colour scheme of a page whose <body> is the area (sign-in and error: they have no frame)
        loose = [s for s in rules if not re.match(r'^(:root(:not\(\[data-theme="light"\]\)|\[data-theme="(dark|light)"\]) |body)?\.nd-other', s)
                 and s not in (':root[data-theme="light"]:has(>body.nd-other)', ':root[data-theme="dark"]:has(>body.nd-other)')]
        assert not loose, f"{name}: {loose[:5]}"


def test_the_day_night_choice_wins_over_the_os_scheme_in_both_directions():
    """<html data-theme> is always set by theme.js. A dark rule may sit under the OS media query only when it
    steps aside for data-theme="light", and every such rule has a twin for data-theme="dark"."""
    for name in ("other.css", "other-gate.css"):
        css = re.sub(r"/\*.*?\*/", "", (ND / name).read_text(encoding="utf-8"), flags=re.S)
        blocks = re.findall(r"@media \(prefers-color-scheme:\s*dark\)\s*\{((?:[^{}]*\{[^}]*\})*)\s*\}", css)
        assert blocks and "prefers-color-scheme:light" not in css.replace(" ", "")
        assert len(blocks) == len(re.findall(r"prefers-color-scheme", css)), "every scheme block was read"
        for block in blocks:
            for selector, body in re.findall(r"([^{}]+)\{([^}]*)\}", block):
                selector = selector.strip()
                assert selector.startswith(':root:not([data-theme="light"]) '), f"{name}: {selector[:60]}"
                twin = selector.replace(':root:not([data-theme="light"])', ':root[data-theme="dark"]') + "{" + body + "}"
                assert twin in css, f"{name}: no data-theme=dark twin for {selector[:60]}"
    gate = (ND / "other-gate.css").read_text(encoding="utf-8")
    for needed in (':root[data-theme="light"]:has(>body.nd-other){color-scheme:light}', ':root[data-theme="dark"]:has(>body.nd-other){color-scheme:dark}'):
        assert needed in gate


def test_the_templates_of_the_area_have_no_inline_style_script_or_handler():
    for name in AREA_TEMPLATES:
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert not re.search(r"<style|<script|\sstyle\s*=|\son[a-z]+\s*=|https?://", without_external_scripts(text)), name
        assert "nd-other" in text, name
    for name in ("login.html", "error.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert EXTERNAL_SCRIPT.findall(text) == ['<script src="/static/nd/theme.js"></script>'], name


def test_an_inline_script_is_still_caught():
    assert "<script" in without_external_scripts('<script>alert(1)</script>')
    assert "<script" in without_external_scripts('<script src="/static/nd/theme.js">alert(1)</script>')
    assert "<script" in without_external_scripts('<script src="//elsewhere.example/x.js"></script>')
    assert "<script" not in without_external_scripts('<script src="/static/nd/theme.js"></script>')


# ---- the error page ------------------------------------------------------------------------------
def test_error_page_explains_in_hebrew_and_never_shows_the_framework_phrase(client):
    missing = client.get("/login/no-such-page", headers=HTML)
    assert missing.status_code == 404 and "הדף לא נמצא" in missing.text and "הכתובת שגויה" in missing.text
    assert "Not Found" not in missing.text and stylesheets(missing.text) == ["/static/app.css", "/static/nd/other-gate.css"]
    assert 'href="/"' in missing.text and '<b class="num">404</b>' in missing.text
    assert "default-src 'self'" in missing.headers["content-security-policy"]
    assert client.get("/login/no-such-page").json() == {"detail": "Not Found"}, "the API answer is unchanged"


def test_error_detail_keeps_a_real_explanation_and_replaces_an_empty_one():
    from app.dashboard.web import ERROR_HELP, ERROR_HELP_DEFAULT, error_detail

    assert error_detail(404, "הדף לא נמצא", "הדירה לא נמצאה") == "הדירה לא נמצאה"
    assert error_detail(404, "הדף לא נמצא", "Not Found") == ERROR_HELP[404]
    assert error_detail(403, "אין הרשאה", "אין הרשאה") == ERROR_HELP[403], "the title is not said twice"
    assert error_detail(403, "אין הרשאה", "Forbidden") == ERROR_HELP[403]
    assert error_detail(405, "אירעה תקלה", "Method Not Allowed") == ERROR_HELP_DEFAULT
    assert error_detail(418, "אירעה תקלה", None) == ERROR_HELP_DEFAULT
    assert error_detail(599, "אירעה תקלה", {"a": 1}) == ERROR_HELP_DEFAULT


def test_too_many_attempts_page_keeps_retry_after(client, monkeypatch):
    from app.core import auth

    monkeypatch.setattr(auth.auth_limiter, "allow", lambda *args, **kwargs: False)
    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    blocked = client.post("/login", data={"phone": "050-1234567", "login_token": token}, headers=HTML)
    assert blocked.status_code == 429 and "יותר מדי ניסיונות" in blocked.text and 'href="/"' in blocked.text
    assert int(blocked.headers["retry-after"]) > 0


def test_unexpected_failure_shows_the_error_page_and_nothing_about_the_failure():
    from app.main import app

    def boom():
        raise RuntimeError("secret-internal-detail")

    def too_large():
        raise HTTPException(status_code=413)

    app.add_api_route("/login/__boom", boom, methods=["GET"], include_in_schema=False)
    app.add_api_route("/login/__large", too_large, methods=["GET"], include_in_schema=False)
    try:
        with TestClient(app, raise_server_exceptions=False) as quiet:
            page = quiet.get("/login/__boom", headers=HTML)
            assert page.status_code == 500 and "אירעה תקלה" in page.text and "משהו השתבש" in page.text
            assert "secret-internal-detail" not in page.text and "RuntimeError" not in page.text and "Traceback" not in page.text
            assert 'href="/"' in page.text and '<b class="num">500</b>' in page.text
            assert "default-src 'self'" in page.headers["content-security-policy"] and page.headers["x-frame-options"] == "DENY"
            plain = quiet.get("/login/__boom")
            assert plain.status_code == 500 and plain.text == "Internal Server Error", "the API answer is unchanged"
            large = quiet.get("/login/__large", headers=HTML)
            assert large.status_code == 413 and "הקובץ גדול מדי" in large.text and "Request Entity Too Large" not in large.text
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") not in ("/login/__boom", "/login/__large")]


# ---- the frame rule, print, and the form memory --------------------------------------------------
def test_the_scene_fills_the_frame_and_the_clipboard_is_an_object_on_its_wall():
    css = (ND / "other.css").read_text(encoding="utf-8")
    root = re.search(r"\n\.nd-other\{(.*?)\n\}", css, flags=re.S).group(1)
    for needed in ("margin:0", "max-width:none", "border:0", "border-radius:0", "box-shadow:none",
                   "padding:var(--nd-top,16px) var(--o-side) var(--nd-foot,40px)", "var(--nd-gutter,14px)", "--o-wall1"):
        assert needed in root, needed
    board = re.search(r"\n\.nd-other--setup::before\{(.*?)\}", css, flags=re.S).group(1)
    assert "background:var(--o-board)" in board and "inset:var(--o-btop) var(--o-side) var(--nd-foot,40px)" in board
    setup_root = re.search(r"\n\.nd-other--setup\{(.*?)\}", css, flags=re.S).group(1)
    assert "background:" not in setup_root.replace("--o-board:", ""), "the root keeps the wall; only the board is wood"
    assert "position:fixed" not in css and "position:sticky" not in css, "nothing of the area is fixed to the window"


def test_print_rules_drop_the_scenery_in_both_sheets():
    for name in ("other.css", "other-gate.css"):
        css = (ND / name).read_text(encoding="utf-8")
        printed = css[css.index("@media print{"):]
        assert "background:none" in printed and "color:#000" in printed and "display:none" in printed, name
    printed = (ND / "other.css").read_text(encoding="utf-8")
    printed = printed[printed.index("@media print{"):]
    for scenery in (".nd-other--setup::before", ".nd-other--setup::after", ".nd-other .btn", ".ow-peep", ".kr-rail", ".aj-lamp"):
        assert scenery in printed, scenery


def test_no_text_of_the_area_is_set_under_12px():
    for name in ("other.css", "other-gate.css"):
        css = re.sub(r"url\([^)]*\)", "", (ND / name).read_text(encoding="utf-8"))
        sizes = [float(v) for v in re.findall(r"font-size:(\d*\.?\d+)rem", css)]
        sizes += [float(v) for v in re.findall(r"font:(?:[\w-]+ )*?(\d*\.?\d+)rem", css)]
        assert sizes and min(sizes) >= 0.75, f"{name}: {min(sizes)}rem"
        assert not re.findall(r"font(?:-size)?:[^;}]*?\b(?:[0-9]|1[01])px", css), name


def test_the_form_memory_never_keeps_secrets_and_only_acts_in_the_area():
    js = (ND / "other.js").read_text(encoding="utf-8")
    for needed in ('"hidden"', '"password"', '"file"', 'el.name !== "confirm"', "sessionStorage.removeItem(KEY)", '.closest(".nd-other")',
                   ".notice.bad", "htmx:afterSwap", "DOMContentLoaded"):
        assert needed in js, needed
    assert "localStorage" not in js and "innerHTML" not in js and "eval(" not in js
    # the copy is taken out by the next page whatever that page is: before the area check, not after it
    init = js[js.index("function init()"):]
    assert init.index("take()") < init.index("if (!roots.length) return;")
    assert "pageshow" in js
