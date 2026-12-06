"""Acceptance criteria 1, 2, 3, 4, 7 and 8 of package 6, on the demo building exactly as
`make seed` leaves it."""
from __future__ import annotations

import re

from sqlalchemy import select

from app.billing import common, ledger
from app.core import files
from app.core import models as m
from app.core.routing import list_routes
from app.core.timeutil import local_today, period_of
from app.dashboard import reports
from tests.conftest import fresh
from tests.dashboard.conftest import (
    ADMIN_PHONE,
    CHAIR_PHONE,
    HTML,
    OWNER_PHONE,
    TREASURER_PHONE,
    flash_of,
    has_text,
    login,
    pdf_links,
    pdf_text,
    post,
)

HREF = re.compile(r'href="(/(?:dashboard|admin|owner)[^"#]*)"')
RESOURCE = re.compile(r'(?:src|href|action)="([^"]*)"')
PER_ROUTE = 2                  # pages opened per route pattern (24 unit statements are one pattern)


def route_patterns(app, prefix: str) -> dict[str, re.Pattern]:
    out = {}
    for path, methods in list_routes(app):
        if "GET" in methods and path.startswith(prefix):
            out[path] = re.compile("^" + re.sub(r"\{[a-z_]+\}", r"[^/]+", re.escape(path).replace(r"\{", "{").replace(r"\}", "}")) + "$")
    return out


def crawl(client, start: str, prefix: str, routes: str | None = None, extra: tuple[str, ...] = ()) -> tuple[dict[str, int], dict[str, int]]:
    """Follow every link of our own pages, at most PER_ROUTE pages per route pattern.
    Returns ({url: status}, {route pattern: pages opened})."""
    patterns = route_patterns(client.app, routes or prefix)
    seen: dict[str, int] = {}
    opened = dict.fromkeys(patterns, 0)
    queue = [start, *extra]
    while queue:
        url = queue.pop(0)
        if url in seen or not url.startswith(prefix):
            continue
        path = url.split("?")[0]
        route = next((name for name, pattern in patterns.items() if pattern.match(path)), None)
        if route is None or opened[route] >= PER_ROUTE:
            continue
        opened[route] += 1
        response = client.get(url, headers=HTML, follow_redirects=False)
        seen[url] = response.status_code
        if "text/html" in response.headers.get("content-type", ""):
            text = response.text
            assert '<html lang="he" dir="rtl">' in text, url                              # criterion 2
            assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in text, url
            # a tel: link (the vendor's phone number dials) loads nothing: it is not an outside asset
            external = [target for target in RESOURCE.findall(text) if not target.startswith(("/", "#", "tel:"))]
            assert not external, f"{url}: links or assets outside the application: {external}"       # no CDN, no network
            assert "<h1" in text, url
            queue.extend(HREF.findall(text.replace("&amp;", "&")))
    return seen, opened


def test_criterion_1_login_with_the_code_from_the_outbox_and_every_committee_screen_opens(client, db, demo):
    home = login(client, CHAIR_PHONE)
    assert home == f"/dashboard/{demo.id}"
    seen, opened = crawl(client, home, f"/dashboard/{demo.id}", "/dashboard/{building_id}", extra=(
        f"{home}/reports/half-year.pdf?year={local_today().year}&half=2", f"{home}/reports/annual-pack.zip?year={local_today().year}"))
    assert all(status == 200 for status in seen.values()), {u: s for u, s in seen.items() if s != 200}
    base = f"/dashboard/{demo.id}"
    for screen in ("", "/units", "/billing", "/debtors", "/tickets", "/expenses", "/payment-batches", "/bank", "/vendors",
                   "/documents", "/reports", "/export"):
        assert seen.get(base + screen) == 200, screen
    # every GET route of the committee dashboard was opened; a route the demo pages do not link to
    # is requested directly and must not fail either
    for route, count in opened.items():
        if count == 0:
            url = re.sub(r"\{[a-z_]+\}", "1", route.replace("{building_id}", str(demo.id)))
            status = client.get(url, headers=HTML).status_code
            assert status in (200, 404), f"{route}: {status}"
    # the screens show the demo data
    overview = client.get(base, headers=HTML).text
    assert "הדקל 12" in overview and "ממתין לאישור" in overview and "קריאה 5" in overview and "תזכורת: דף בנק" in overview
    assert "דנה לוי" in client.get(base + "/units", headers=HTML).text
    assert "מכתב התראה לפני תביעה ממתין לאישור" in client.get(base + "/debtors", headers=HTML).text


def test_criterion_1_admin_and_owner_screens_open(client, db, demo):
    assert login(client, ADMIN_PHONE) == "/admin"
    seen, opened = crawl(client, "/admin", "/admin")
    assert all(status == 200 for status in seen.values()), {u: s for u, s in seen.items() if s != 200}
    for screen in ("/admin", "/admin/handoff", "/admin/leads", "/admin/vendors", "/admin/costs", "/admin/jobs",
                   "/admin/reports", "/admin/users"):
        assert seen.get(screen) == 200, screen
    # the desk links to the waiting conversation and to the other recent one (tape lines and phone rows)
    assert opened["/admin/handoff/{conversation_id}"] == 2
    jobs = client.get("/admin/jobs", headers=HTML).text
    assert "retry_failed_charges" in jobs and "דירה 20" in jobs and "חודשים שסגירתם חסומה" in jobs
    # the admin may open a building, but sees why approvals are not his
    ticket = client.get(f"/dashboard/{demo.id}/tickets/5", headers=HTML).text
    assert "האישור אינו זמין לך" in ticket and "מנהל החברה אינו מאשר בשם הנציגות" in ticket and "אישור ההצעה של" not in ticket

    assert login(client, OWNER_PHONE) == "/owner"
    seen, _ = crawl(client, "/owner", "/owner")
    assert all(status == 200 for status in seen.values()), {u: s for u, s in seen.items() if s != 200}
    assert any("/owner/units/" in url for url in seen) and any("/owner/reports/" in url for url in seen)


def test_criterion_3_and_7_monthly_report_pdf_text_totals_and_invoice_links(client, db, demo):
    period = common.shift_period(period_of(local_today()), -3)          # the month the demo closed and sent
    report = reports.get_report(db, demo.id, period)
    assert report.status == m.ReportStatus.SENT and report.committee_pdf_path and report.residents_pdf_path
    storage = files.get_storage()
    pdf = storage.read(report.committee_pdf_path)
    assert pdf[:5] == b"%PDF-"
    text = pdf_text(pdf)
    for hebrew in ("דוח חודשי", "חשבון הבנק של הבניין", "הכנסות לפי סוג", "הוצאות לפי קטגוריה וספק", "פירוט ההוצאות והחשבוניות",
                   "אחוז הגבייה", "חוב כולל", "קריאות שירות", "אירועי חירום", "משימות תקופתיות", "דמי הניהול ששולמו לחברה",
                   "מבריק שירותי ניקיון", "הדקל 12", "רעננה"):
        assert has_text(hebrew, text), hebrew

    start, end = common.period_start(period), common.period_end(period)
    totals = ledger.ledger_totals(db, demo.id, start, end)
    assert totals.income_agorot > 0 and totals.expenses_agorot > 0
    stored = report.totals_json
    assert stored["income_agorot"] == totals.income_agorot and stored["expenses_agorot"] == totals.expenses_agorot
    assert stored["expenses_by_category"] == totals.expenses_by_category and stored["income_by_type"] == totals.income_by_type
    assert stored["bank_closing_agorot"] == ledger.reconcile(db, demo.id, end).bank_balance_agorot
    for amount in (totals.income_agorot, totals.expenses_agorot, totals.net_agorot, stored["bank_closing_agorot"],
                   stored["bank_opening_agorot"], *totals.expenses_by_category.values(), *totals.income_by_type.values()):
        assert common.ils(amount) in text, f"{common.ils(amount)} is not printed in the report"
    collection = ledger.collection_status(db, demo.id, period)
    assert collection.rate_text in text and stored["collection_rate_bp"] == collection.rate_bp

    # criterion 7: every expense line has a link, and the link downloads the invoice file
    expense_ids = [e.expense_id for e in ledger.ledger_entries(db, demo.id, start, end) if e.kind == "expense"]
    links = pdf_links(pdf)
    assert len(expense_ids) >= 5 and len(links) == len(expense_ids)
    login(client, CHAIR_PHONE)
    with_file = 0
    for expense_id in expense_ids:
        url = f"http://testserver/dashboard/{demo.id}/expenses/{expense_id}/invoice"
        assert url in links
        response = client.get(url)
        assert response.status_code == 200 and response.content[:5] == b"%PDF-"
        expense = db.get(m.Expense, expense_id)
        if expense.invoice_file_path:
            assert response.content == storage.read(expense.invoice_file_path), "the link serves the stored invoice file"
            with_file += 1
        else:                       # a clearing fee has no invoice: the link serves a voucher page that says so
            assert expense.category == common.CLEARING_FEE_CATEGORY and has_text("אסמכתה להוצאה", pdf_text(response.content))
    assert with_file >= 4


def test_criterion_4_residents_version_names_no_unit_and_no_person_in_the_context_of_debt(client, db, demo):
    period = common.shift_period(period_of(local_today()), -3)
    data = reports.report_data(db, demo.id, period)
    assert data["debts"], "the demo building has debtors, so the committee version has something to show"
    committee = pdf_text(reports.monthly_report_pdf(data, "committee"))
    residents = pdf_text(reports.monthly_report_pdf(data, "residents"))
    squeezed = re.sub(r"\s+", "", residents)
    assert not re.search(r"דירה\d", squeezed) and not re.search(r"\dהריד", squeezed), "a unit number in the residents' version"
    people = list(db.scalars(select(m.Person)))
    assert len(people) >= 30
    for person in people:
        assert not has_text(person.full_name, residents), f"{person.full_name} appears in the residents' version"
    assert "חסוי" not in residents and not has_text("חסוי", residents)
    assert common.ils(data["total_debt_agorot"]) in residents, "the debt is shown as one total"
    # the committee version does carry the detail (so the scan above is not vacuous)
    assert has_text("חסוי", committee) and has_text("חוב בפיגור", committee)
    assert all(common.ils(d["overdue_agorot"]) in committee for d in data["debts"])
    # the residents' links go to the owner area, never to the committee dashboard
    links = pdf_links(reports.monthly_report_pdf(data, "residents"))
    assert links and all("/owner/expenses/" in link and "/dashboard/" not in link for link in links)


def test_criterion_8_approving_a_quote_and_a_warning_letter_from_the_screen(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)
    chair = db.scalar(select(m.Person).where(m.Person.phone_e164 == "+972501234567"))

    # ---- quote ----
    page = client.get(f"{base}/tickets/5", headers=HTML).text
    assert page.count("אישור ההצעה של") == 3 and "מומלצת" in page
    quote = db.scalar(select(m.Quote).where(m.Quote.ticket_id == 5).order_by(m.Quote.amount_agorot))
    done = post(client, f"{base}/tickets/5/approve", {"quote_id": quote.id, "note": "מאושר"})
    assert flash_of(client, done).startswith("good: ההצעה אושרה")
    fresh(db)
    ticket = db.get(m.Ticket, 5)
    assert ticket.status == m.TicketStatus.ASSIGNED and ticket.approved_by_person_id == chair.id
    assert ticket.assigned_vendor_id == quote.vendor_id and ticket.approved_agorot == 564_040      # 4,780 + 18% VAT
    assert db.get(m.Quote, quote.id).status == m.QuoteStatus.CHOSEN
    row = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "ticket_approved", m.AuditLog.entity_id == 5))
    assert row is not None and row.actor == f"person:{chair.id}" and row.building_id == demo.id
    assert row.after_json["quote_id"] == quote.id
    work_orders = [o for o in db.scalars(select(m.Outbox)) if (o.payload_json or {}).get("template") == "vendor_work_order"]
    assert len(work_orders) == 1

    # ---- warning letter ----
    action = db.scalar(select(m.DebtAction).where(m.DebtAction.stage == m.DebtStage.WARNING_LETTER))
    assert action.approved_by_person_id is None
    done = post(client, f"{base}/debtors/letters/{action.id}/approve")
    assert flash_of(client, done).startswith("good: המכתב אושר")
    fresh(db)
    action = db.get(m.DebtAction, action.id)
    assert action.approved_by_person_id == chair.id and action.delivery_proof.startswith("whatsapp:outbox:")
    row = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "warning_letter_approved"))
    assert row is not None and row.actor == f"person:{chair.id}" and row.after_json["debt_action_id"] == action.id
    assert "מכתב התראה לפני תביעה ממתין לאישור" not in client.get(f"{base}/debtors", headers=HTML).text


def test_own_unit_rule_is_shown_and_enforced_for_the_chair_and_open_to_the_treasurer(client, db, demo):
    base = f"/dashboard/{demo.id}"
    login(client, CHAIR_PHONE)                       # the chair owns units 1 and 2; ticket 6 concerns unit 2
    page = client.get(f"{base}/tickets/6", headers=HTML).text
    assert "הקריאה נוגעת לדירה שלך" in page and "אישור ההצעה של" not in page
    quote = db.scalar(select(m.Quote).where(m.Quote.ticket_id == 6))
    forged = post(client, f"{base}/tickets/6/approve", {"quote_id": quote.id})         # the form is not offered; post it anyway
    assert "bad: " in flash_of(client, forged)
    fresh(db)
    assert db.get(m.Ticket, 6).status == m.TicketStatus.AWAITING_APPROVAL and db.get(m.Ticket, 6).approved_by_person_id is None
    assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "ticket_approved", m.AuditLog.entity_id == 6)) is None

    login(client, TREASURER_PHONE)
    assert "אישור ההצעה של" in client.get(f"{base}/tickets/6", headers=HTML).text
    done = post(client, f"{base}/tickets/6/approve", {"quote_id": quote.id})
    assert flash_of(client, done).startswith("good: ")
    fresh(db)
    assert db.get(m.Ticket, 6).status == m.TicketStatus.ASSIGNED
