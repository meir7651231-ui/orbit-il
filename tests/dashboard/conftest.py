"""Helpers of the dashboard tests: logging in through the real login screens (the code is
read from the mock messaging provider), CSRF tokens, PDF text, and the demo building."""
from __future__ import annotations

import importlib.util
import re
from io import BytesIO

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from app.adapters import factory
from app.core import models as m
from tests.conftest import REPO

CHAIR_PHONE, TREASURER_PHONE, ADMIN_PHONE = "050-1234567", "050-1234514", "050-0000001"
OWNER_PHONE = "050-1234517"            # owners[7] of the seed: an owner_viewer user, owner of unit 9
TENANT_PHONE = "050-1234610"           # tenants[0] of the seed: rents unit 4
HTML = {"Accept": "text/html"}


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def demo(db):
    """The demo building exactly as `make seed` leaves it (both seed scripts)."""
    building_id = load_script("seed_demo").seed()["building_id"]
    assert load_script("seed_dashboard_demo").main() == 0
    db.rollback()
    return db.get(m.Building, building_id)


def last_code() -> str:
    for sent in reversed(factory.get_messaging().sent):
        match = re.search(r"קוד הכניסה[^\d]*(\d{6})", str(sent["payload"].get("body", "")))
        if match:
            return match.group(1)
    raise AssertionError("no login code was sent")


def hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match, f"no hidden field {name}"
    return match.group(1)


def login(client, phone: str) -> str:
    """Log in through the screens. Returns the path the user lands on."""
    client.cookies.clear()
    token = hidden(client.get("/login", headers=HTML).text, "login_token")
    asked = client.post("/login", data={"phone": phone, "login_token": token}, headers=HTML)
    assert asked.status_code == 200 and 'name="code"' in asked.text
    done = client.post("/login/verify", data={"phone": phone, "code": last_code(), "login_token": token},
                       headers=HTML, follow_redirects=False)
    assert done.status_code == 303, done.text[-300:]
    client.home = done.headers["location"]
    return client.home


def csrf(client, path: str) -> str:
    page = client.get(path, headers=HTML)
    assert page.status_code == 200, f"{path}: {page.status_code}"
    return hidden(page.text, "csrf_token")


def post(client, path: str, data: dict | None = None, *, token_from: str | None = None, files=None):
    """POST a form of the dashboard with the session's CSRF token; returns the response (303)."""
    token = csrf(client, token_from or client.home)
    return client.post(path, data={**(data or {}), "csrf_token": token}, files=files, headers=HTML, follow_redirects=False)


def flash_of(client, response) -> str:
    """The one-shot message the next page shows after a redirect."""
    assert response.status_code == 303, f"{response.status_code}: {response.text[-400:]}"
    page = client.get(response.headers["location"], headers=HTML)
    match = re.search(r'<div class="notice (good|bad)" role="(?:alert|status)">(.*?)</div>', page.text, re.S)
    return f"{match.group(1)}: {match.group(2)}" if match else ""


def pdf_text(data: bytes) -> str:
    return "".join(page.extract_text() for page in PdfReader(BytesIO(data)).pages)


def has_text(needle: str, haystack: str) -> bool:
    """Is the phrase in text extracted from a PDF? Extraction may return Hebrew in visual
    (reversed) order, and it moves numbers inside a right-to-left line, so a phrase that
    mixes Hebrew and digits is accepted when each of its words is there."""
    squeezed = re.sub(r"\s+", "", haystack)
    target = re.sub(r"\s+", "", needle)
    if target in squeezed or target[::-1] in squeezed:
        return True
    words = needle.split()
    return any(ch.isdigit() for ch in needle) and all(w in squeezed or w[::-1] in squeezed for w in words)


def pdf_links(data: bytes) -> list[str]:
    links = []
    for page in PdfReader(BytesIO(data)).pages:
        for annotation in page.get("/Annots") or []:
            action = annotation.get_object().get("/A")
            if action is not None and "/URI" in action:
                links.append(str(action["/URI"]))
    return links


def person_by_phone(db, local: str) -> m.Person:
    return db.scalar(select(m.Person).where(m.Person.phone_e164 == "+972" + local.replace("-", "")[1:]))
