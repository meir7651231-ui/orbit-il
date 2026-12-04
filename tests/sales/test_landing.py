"""Package 7, acceptance criteria 1 and 3: the landing page opens locally with no external
dependency, is RTL, is well-formed HTML, and its calculator starts from 100 NIS per apartment.

No HTML validator is installed in the project (and nothing may be fetched), so the check here is
a strict structural one written for this page: every element is closed in order, block elements
do not sit inside <p>, ids are unique, and every label / anchor / aria reference points at an
element that exists. The real-browser check is tests/sales/browser_check.cjs.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

import pytest

from app.dashboard import routes_leads as rl
from tests.sales.conftest import LANDING

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BLOCK = {"address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset", "figure", "footer", "form",
         "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main", "nav", "ol", "p", "pre", "section", "table", "ul"}
# inline SVG drawings (design/marketing): the brand mark, the building of the hero, the line icons
SVG = {"svg", "g", "path", "rect", "circle", "ellipse", "symbol", "use"}
KNOWN = VOID | BLOCK | SVG | {"a", "body", "button", "dd", "dt", "figcaption", "head", "html", "label", "li", "noscript",
                              "option", "script", "select", "small", "span", "strong", "summary", "tbody", "td", "th",
                              "thead", "title", "tr", "em"}
PAGES = ["index.html", "privacy.html"]


class Checker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.doctype = ""
        self.elements: list[tuple[str, dict[str, str | None]]] = []
        self.ids: list[str] = []
        self.text: list[str] = []

    def handle_decl(self, decl: str) -> None:
        self.doctype = decl

    def handle_starttag(self, tag: str, attrs) -> None:
        line = self.getpos()[0]
        attributes = dict(attrs)
        if len(attributes) != len(attrs):
            self.errors.append(f"line {line}: <{tag}> repeats an attribute")
        if tag not in KNOWN:
            self.errors.append(f"line {line}: unknown element <{tag}>")
        if tag in BLOCK and "p" in self.stack:
            self.errors.append(f"line {line}: <{tag}> inside <p>")
        if tag in ("a", "button") and tag in self.stack:
            self.errors.append(f"line {line}: nested <{tag}>")
        self.elements.append((tag, attributes))
        if attributes.get("id"):
            self.ids.append(attributes["id"])
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.errors.append(f"line {self.getpos()[0]}: self-closing <{tag}/> is not HTML syntax")

    def handle_endtag(self, tag: str) -> None:
        line = self.getpos()[0]
        if tag in VOID:
            self.errors.append(f"line {line}: </{tag}> closes a void element")
        elif not self.stack or self.stack[-1] != tag:
            self.errors.append(f"line {line}: </{tag}> does not match <{self.stack[-1] if self.stack else 'nothing'}>")
            if tag in self.stack:
                while self.stack.pop() != tag:
                    pass
        else:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "script" not in self.stack and "style" not in self.stack:
            self.text.append(data)


def parse(name: str) -> Checker:
    checker = Checker()
    checker.feed((LANDING / name).read_text(encoding="utf-8"))
    checker.close()
    return checker


@pytest.mark.parametrize("name", PAGES)
def test_html_is_well_formed(name):
    page = parse(name)
    assert page.errors == []
    assert page.stack == [], f"unclosed elements: {page.stack}"
    assert page.doctype.lower() == "doctype html"
    tags = [tag for tag, _ in page.elements]
    assert tags[0] == "html" and tags.count("html") == tags.count("head") == tags.count("body") == 1
    assert tags.count("title") == 1 and tags.count("main") == 1 and tags.count("h1") == 1
    html = dict(page.elements[0][1])
    assert html.get("dir") == "rtl" and html.get("lang") == "he"
    metas = [attrs for tag, attrs in page.elements if tag == "meta"]
    assert any(meta.get("charset") == "utf-8" for meta in metas)
    assert any(meta.get("name") == "viewport" and "width=device-width" in (meta.get("content") or "") for meta in metas)
    assert len(page.ids) == len(set(page.ids)), "duplicate ids"


@pytest.mark.parametrize("name", PAGES)
def test_references_point_at_existing_elements(name):
    page = parse(name)
    ids = set(page.ids)
    for tag, attrs in page.elements:
        if tag == "label":
            assert attrs.get("for") in ids, f"label for={attrs.get('for')}"
        for attribute in ("aria-labelledby", "aria-describedby"):
            for target in (attrs.get(attribute) or "").split():
                assert target in ids, f"{attribute}={target}"
        href = attrs.get("href") or ""
        if tag == "a" and href.startswith("#"):
            assert href[1:] in ids, f"href={href}"
        if tag in ("input", "select") and attrs.get("type") != "hidden":
            assert attrs.get("id") in {a.get("for") for t, a in page.elements if t == "label"}, f"no label: {attrs}"
        if tag == "img":
            assert "alt" in attrs


@pytest.mark.parametrize("name", PAGES)
def test_no_external_dependency_and_nothing_inline(name):
    """Criterion 1: opens locally without a CDN. Also what the page's Content-Security-Policy needs."""
    page = parse(name)
    for tag, attrs in page.elements:
        assert "style" not in attrs, f"inline style on <{tag}>"
        assert not [key for key in attrs if key.startswith("on")], f"inline handler on <{tag}>"
        for attribute in ("src", "srcset", "poster", "data"):
            assert attribute not in attrs or tag == "script", f"{attribute} on <{tag}>"
        if tag == "script":
            assert attrs.get("src") == "app.js"
        if tag == "link":       # the stylesheet, and the page's own icon (a local SVG file of the landing folder)
            assert (attrs.get("rel"), attrs.get("href")) in {("stylesheet", "style.css"), ("icon", "favicon.svg")}
        if tag == "use":        # icons come from the sprite inside the page, never from another file
            assert (attrs.get("href") or "").startswith("#") and "xlink:href" not in attrs
        if tag == "form":
            assert not re.match(r"^(https?:)?//", attrs.get("action") or "")
    assert "style" not in [tag for tag, _ in page.elements]
    # the only absolute URLs are plain links the visitor may click (the source of the market price)
    links = [attrs["href"] for tag, attrs in page.elements if tag == "a" and re.match(r"^(https?:)?//", attrs.get("href") or "")]
    assert set(links) <= {rl.MARKET_SOURCE_URL}


def test_stylesheet_and_script_load_nothing_from_the_network():
    css = (LANDING / "style.css").read_text(encoding="utf-8")
    assert "@import" not in css and "url(" not in css and "http" not in css
    script = (LANDING / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"https?://|//cdn|import\s*\(|XMLHttpRequest|sendBeacon|WebSocket|document\.cookie|localStorage", script)
    assert script.count("fetch(") == 1 and 'form.getAttribute("action")' in script     # one request: the form itself


def test_css_has_phone_layout_and_focus_style():
    css = (LANDING / "style.css").read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")
    assert ":focus-visible" in css and "prefers-reduced-motion" in css
    assert "min-width: 620px" in css and "min-width: 900px" in css      # phone first, wider layouts added on top


def test_lead_form_matches_the_server():
    page = parse("index.html")
    forms = [attrs for tag, attrs in page.elements if tag == "form" and attrs.get("id") == "lead-form"]
    assert forms and forms[0].get("action") == "/leads" and forms[0].get("method") == "post"
    names = {attrs.get("name") for tag, attrs in page.elements if tag in ("input", "select") and attrs.get("name")}
    assert {"contact_name", "phone", "address", "city", "units_count", "current_manager", "current_fee", "consent",
            "website"} <= names
    options = {attrs.get("value") for tag, attrs in page.elements if tag == "option"}
    assert options == set(rl.MANAGERS) | {""}
    consent = [attrs for tag, attrs in page.elements if attrs.get("name") == "consent"][0]
    assert consent.get("type") == "checkbox" and "required" in consent and "checked" not in consent
    text = re.sub(r"\s+", " ", "".join(page.text))
    assert rl.CONSENT_TEXT in text, "the consent wording on the page must be the one the server records"
    assert any(tag == "a" and attrs.get("href") == "privacy.html" for tag, attrs in page.elements)
    assert "לא נשלח פרסומות" in text


def test_privacy_notice_covers_the_notice_duties():
    text = re.sub(r"\s+", " ", "".join(parse("privacy.html").text))
    for part in ("מי אחראי למידע", "איזה מידע נאסף", "למה אנחנו משתמשים בו", "האם חובה למסור", "למי המידע נמסר",
                 "הזכויות שלכם", "לעיין", "לתקן", "אין חובה חוקית"):
        assert part in text, part


def test_calculator_defaults_and_price_rule():
    """Criterion 3: the calculator shows the saving against the visitor's input; the default is 100 NIS."""
    page = parse("index.html")
    inputs = {attrs.get("id"): attrs for tag, attrs in page.elements if tag == "input"}
    assert inputs["calc-fee"].get("value") == "100"
    assert inputs["calc-units"].get("value") == "24"
    script = (LANDING / "app.js").read_text(encoding="utf-8")
    assert f"FEE_PER_UNIT = {rl.FEE_PER_UNIT_AGOROT // 100};" in script
    assert f"MIN_FEE = {rl.MIN_FEE_AGOROT // 100};" in script
    assert f"MIN_UNITS = {rl.MIN_UNITS}, MAX_UNITS = {rl.MAX_UNITS};" in script
    # the numbers printed in the page before the script runs are the ones the rule gives for the defaults
    text = re.sub(r"\s+", " ", "".join(page.text))
    quote = rl.make_quote(24, 10_000)
    assert quote.monthly_agorot == 93_600 and quote.saving_agorot == 146_400
    assert "חיסכון של 1,464 ₪ לחודש, 17,568 ₪ בשנה." in text
    for units, shown in ((12, "590"), (24, "936"), (40, "1,560")):
        assert rl.monthly_fee_agorot(units) == int(shown.replace(",", "")) * 100
        assert f"{shown} ₪" in text


def test_page_is_open_about_the_automatic_assistant():
    text = re.sub(r"\s+", " ", "".join(parse("index.html").text))
    assert "עוזר אוטומטי" in text and "בינה מלאכותית" in text and "מאחוריו יש אדם" in text
    assert "המחשה" in text                                   # the chat in the page is marked as an illustration
