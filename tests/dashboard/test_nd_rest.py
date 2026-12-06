"""The committee pages of the "rest" area in the new design (vendors, expenses, billing,
payment lists, documents, reports, export): the one figure the design added to a handler,
the empty states, and the rules every page of the area must keep (one scoped root, a strict
Content-Security-Policy with nothing inline)."""
from __future__ import annotations

import re

from sqlalchemy import func, select

from app.billing import expenses
from app.core import models as m
from app.dashboard import alerts
from tests.conftest import REPO, auth_headers, fresh
from tests.dashboard.conftest import HTML, login, post
from tests.dashboard.test_screens import phone_of, world  # noqa: F401  (pytest fixture)

PAGES = {"vendors": "vendors", "expenses": "expenses", "billing": "billing", "payment-batches": "batches",
         "documents": "documents", "reports": "reports", "export": "export"}


def main_of(html: str) -> str:
    """What the page itself drew: the inside of <main>, without the frame around it (the panel, the
    doors and the floor sign are the shell's, and have markup of their own)."""
    parts = re.split(r'<main id="main"[^>]*>', html, maxsplit=1)
    assert len(parts) == 2, "the page has no <main id=\"main\">"
    return parts[1].split("</main>", 1)[0]


def scene_of(html: str) -> str:
    """The scene of a rest page: from its .nd-rest root to the end of <main>."""
    main = main_of(html)
    assert '<div class="nd-rest nd-rest--' in main
    return main[main.index('<div class="nd-rest nd-rest--'):]


def spike_of(html: str) -> str:
    """The receipt spike beside the title of the expenses page (one slip for each waiting expense)."""
    match = re.search(r'<div class="nr-spike[^"]*" aria-hidden="true">(.*?)</div>', scene_of(html))
    assert match, "no receipt spike"
    return match.group(1)


def test_expenses_page_counts_what_waits_for_approval_and_what_has_no_invoice(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    empty = client.get(f"{base}/expenses", headers=HTML).text
    assert "עוד לא נרשמו הוצאות." in empty
    assert re.search(r'<b class="num">0</b><span>ממתינות לאישור</span>', empty) and "סכום הממתינות" not in empty
    assert '<div class="nr-spike" aria-hidden="true"></div>' in empty and spike_of(empty) == ""   # nothing on the spike

    fresh(db)
    expenses.record_expense(db, building.id, category="חשמל", amount_agorot=30_000, invoice_number="E-1")
    expenses.record_expense(db, building.id, category="גינון", amount_agorot=12_050, invoice_number="G-2")
    expenses.record_expense(db, building.id, category="שונות", amount_agorot=5_000)
    db.commit()
    page = client.get(f"{base}/expenses", headers=HTML).text
    assert re.search(r'<b class="num">3</b><span>ממתינות לאישור</span>', page)
    assert re.search(r'<b class="num">470\.50 <small>₪</small></b><span>סכום הממתינות</span>', page)
    assert re.search(r'<b class="num">1</b><span>בלי חשבונית</span>', page)
    # one slip for each on the spike (counted on the spike: the frame draws <i> elements of its own)
    assert page.count('<tr class="nr-wait">') == 3 and spike_of(page).count("<i></i>") == 3
    assert page.count("אישור ההוצאה</button>") == 3


def test_rest_pages_have_one_scoped_root_and_nothing_inline(client, db, world):  # noqa: F811
    base = world["base"]
    login(client, phone_of(world["chair"]))
    for path, modifier in PAGES.items():
        response = client.get(f"{base}/{path}", headers=HTML)
        assert response.status_code == 200, path
        main = main_of(response.text)
        assert main.count('class="nd-rest nd-rest--') == 1 and f'class="nd-rest nd-rest--{modifier}"' in main, path
        assert not re.search(r"<style|<script|\sstyle=|\son[a-z]+=", main), path
        # the scene is the last thing in <main>: the frame stretches it to the bottom of the window
        assert main.rstrip().endswith("</div>") and scene_of(response.text).count("<h1") == 1, path
        assert "script-src 'self'" in response.headers["content-security-policy"], path


def test_rest_pages_say_so_when_there_is_nothing_to_show(client, db, world):  # noqa: F811
    base = world["base"]
    login(client, phone_of(world["chair"]))
    texts = {"payment-batches": "אין הוצאות מאושרות שממתינות לתשלום.", "documents": "עוד לא הועלו מסמכים.",
             "reports": "עוד לא נסגר חודש.", "billing?period=2026-10": "אין חיובים בחודש הזה."}
    for path, text in texts.items():
        assert text in client.get(f"{base}/{path}", headers=HTML).text, path
    assert "לא התקבלו תשלומים בחודש הזה." in client.get(f"{base}/billing?period=2026-10", headers=HTML).text


def test_expense_figures_count_every_page_and_the_pager_keeps_them(client, db, world):  # noqa: F811
    """The figures beside the title are of the whole list, not of the page on screen; a long
    invoice number is a link that may wrap (it never widens the row)."""
    building, base = world["building"], world["base"]
    for index in range(45):
        expenses.record_expense(db, building.id, category="חשמל", amount_agorot=10_007 + index,
                                invoice_number=None if index % 9 == 0 else "INV-" + "9" * 56)
    db.commit()
    login(client, phone_of(world["chair"]))
    total = sum(10_007 + index for index in range(45))
    for query, rows in (("", 40), ("?page=2", 5)):
        page = client.get(f"{base}/expenses{query}", headers=HTML).text
        assert re.search(r'<b class="num">45</b><span>ממתינות לאישור</span>', page), query
        assert f'<b class="num">{total // 100:,}.{total % 100:02d} <small>₪</small></b>' in page, query
        assert re.search(r'<b class="num">5</b><span>בלי חשבונית</span>', page), query
        assert page.count('<tr class="nr-wait">') == rows and page.count("אישור ההוצאה</button>") == rows, query
    assert f'href="{base}/expenses?page=2"' in client.get(f"{base}/expenses", headers=HTML).text
    assert 'class="nr-doc"' in page and "INV-" + "9" * 56 in page


def test_someone_who_may_not_approve_or_sign_sees_why_and_the_admin_gets_the_edit_link(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    expense = expenses.record_expense(db, building.id, category="גינון", amount_agorot=5_000, invoice_number="G-1")
    db.flush()
    expenses.approve_expense(db, expense.id, world["chair"].person_id)
    expenses.create_payment_batch(db, building.id, notify_committee=False)
    expenses.record_expense(db, building.id, category="מים", amount_agorot=7_000, invoice_number="W-1")
    db.commit()
    admin = {**auth_headers(world["admin"]), **HTML}
    waiting = client.get(f"{base}/expenses", headers=admin).text
    assert "האישור אינו זמין לך." in waiting and "אישור ההוצאה</button>" not in waiting
    lists = client.get(f"{base}/payment-batches", headers=admin).text
    assert alerts.NOT_SIGNATORY in lists and "ביצעתי את כל ההעברות</button>" not in lists
    assert f'href="/admin/buildings/{building.id}/vendors"' in client.get(f"{base}/vendors", headers=admin).text
    login(client, phone_of(world["chair"]))
    assert "ביצעתי את כל ההעברות</button>" in client.get(f"{base}/payment-batches", headers=HTML).text
    # the chair gets no link into the admin screens anywhere in the page's own content
    assert "/admin/buildings/" not in main_of(client.get(f"{base}/vendors", headers=HTML).text)


def test_rest_stylesheet_stays_scoped_and_keeps_long_text_inside_the_page():
    """Every rule of the area lives under .nd-rest; the guards against sideways scrolling and
    against stars that say nothing without the script stay in the file."""
    css = re.sub(r"/\*.*?\*/", "", (REPO / "app/static/nd/rest.css").read_text(encoding="utf-8"), flags=re.S)
    css = re.sub(r'url\("data:[^"]*"\)', "url()", css)
    for selector_list in re.findall(r"(?:^|[{}])\s*([^{}@]+?)\s*\{", css):
        if re.fullmatch(r"(?:from|to|[\d.]+%)(?:\s*,\s*(?:from|to|[\d.]+%))*", selector_list):
            continue                                                    # keyframe steps
        for selector in re.split(r",(?![^(]*\))", selector_list):
            assert ".nd-rest" in selector, selector
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", (REPO / "app/static/nd/rest.css").read_text(encoding="utf-8"))
    assert ".nd-rest .nr-stars:not(.on){display:none}" in css
    assert ".nd-rest .nr-lines .grow{flex:1 1 220px;min-width:0;overflow-wrap:anywhere}" in css
    assert ".nd-rest .nr-table a.nr-doc{display:inline;white-space:normal;overflow-wrap:break-word}" in css
    assert 'classList.add("on")' in (REPO / "app/static/nd/rest.js").read_text(encoding="utf-8")


# ---- one item reads in the singular ------------------------------------------------------------
def figure(page: str, number: int, label: str) -> bool:
    return re.search(rf'<b class="num">{number}</b><(?:span|small)>{re.escape(label)}</(?:span|small)>', scene_of(page)) is not None


def test_one_item_reads_in_the_singular_in_the_headings(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    fresh(db)
    expense = expenses.record_expense(db, building.id, category="חשמל", amount_agorot=30_000, invoice_number="E-1")
    db.commit()
    page = client.get(f"{base}/expenses", headers=HTML).text
    assert figure(page, 1, "ממתינה לאישור") and "1</b><span>ממתינות" not in page
    assert "סכום הממתינה</span>" in page
    lists = client.get(f"{base}/payment-batches", headers=HTML).text
    assert "הוצאה אחת עוד ממתינה ל<a" in lists and "1 הוצאות" not in lists
    assert figure(lists, 0, "ממתינות לרשימה") and figure(lists, 0, "רשימות לביצוע") and figure(lists, 0, "רשימות שבוצעו")

    fresh(db)
    expenses.approve_expense(db, expense.id, world["chair"].person_id)
    missing = expenses.record_expense(db, building.id, category="שונות", amount_agorot=5_000, invoice_number="X")
    db.flush()
    expenses.approve_expense(db, missing.id, world["chair"].person_id)
    missing.invoice_number = None
    db.commit()
    lists = client.get(f"{base}/payment-batches", headers=HTML).text
    assert figure(lists, 1, "ממתינה לרשימה")
    assert "<strong>הוצאה מאושרת אחת בלי חשבונית</strong> אינה נכנסת לרשימה" in lists
    fresh(db)
    expenses.create_payment_batch(db, building.id, notify_committee=False)
    db.commit()
    lists = client.get(f"{base}/payment-batches", headers=HTML).text
    assert figure(lists, 1, "רשימה לביצוע") and figure(lists, 0, "רשימות שבוצעו")

    fresh(db)
    db.add(m.MonthlyReport(building_id=building.id, period="2026-10", status=m.ReportStatus.SENT))
    db.add(m.MonthlyReport(building_id=building.id, period="2026-11", status=m.ReportStatus.BLOCKED,
                           totals_json={"blocked": True, "gaps": [{"kind": "difference", "text": "הפרש לא מוסבר"}]}))
    db.commit()
    reports = client.get(f"{base}/reports", headers=HTML).text
    assert figure(reports, 1, "דוח שנשלח") and figure(reports, 1, "חודש חסום")
    assert "עד שהפער הזה ייסגר:" in reports and "הפרש לא מוסבר" in reports

    vendors = client.get(f"{base}/vendors", headers=HTML).text
    count = len(world["vendors"])
    assert figure(vendors, count, "ספק באלפון" if count == 1 else "ספקים באלפון")
    # billing: the three figures of the till follow the number of units
    for period in ("2026-11", "2026-12"):
        till = client.get(f"{base}/billing?period={period}", headers=HTML).text
        numbers = dict((label, int(n)) for n, label in re.findall(r'<b class="num">(\d+)</b><small>([^<]+)</small>', till))
        assert len(numbers) == 3 and sum(numbers.values()) == 6, numbers
        for label, n in numbers.items():
            assert (label in ("שילמה במלואו", "שילמה חלק", "טרם שילמה")) == (n == 1), numbers


def test_special_charge_for_one_unit_says_one_unit(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    for unit in list(db.scalars(select(m.Unit).where(m.Unit.building_id == building.id)))[1:]:
        unit.active = False
    db.commit()
    login(client, phone_of(world["chair"]))
    fresh(db)
    done = post(client, f"{base}/billing/special-charge", {"description": "גג", "per_unit": "100", "period": "2026-12", "confirm": "yes"})
    assert done.status_code == 303, done.text[-300:]
    assert "נוצר חיוב מיוחד לדירה אחת." in client.get(done.headers["location"], headers=HTML).text


# ---- a pad that was not accepted comes back open, with what was typed and the reason -------------
def pad_of(page: str, pad: str) -> str:
    """The <details> of a pad, as drawn."""
    match = re.search(rf'<details class="[^"]*" id="pad-{pad}"( open)?>.*?</details>', scene_of(page), flags=re.S)
    assert match, f"no pad {pad}"
    return match.group(0)


def refused(response, pad: str, reason: str) -> str:
    """The page of a refused form: 422, the reason at the top with a link to the pad, and the pad open with it."""
    assert response.status_code == 422, f"{response.status_code}: {response.text[-300:]}"
    scene = scene_of(response.text)
    assert f'role="alert"><strong>הטופס לא נשלח, ודבר לא נשמר.</strong> {reason}' in scene
    assert f'<a href="#pad-{pad}">לטופס</a>' in scene
    drawn = pad_of(response.text, pad)
    assert f'id="pad-{pad}" open>' in drawn and f'<p class="nr-pad-error" id="err-{pad}">{reason}' in drawn
    assert f'aria-describedby="err-{pad}" autofocus' in drawn
    return drawn


def test_a_refused_expense_voucher_comes_back_open_with_what_was_typed(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    vendor = world["vendors"]["plumber"] if "plumber" in world["vendors"] else next(iter(world["vendors"].values()))
    login(client, phone_of(world["chair"]))
    closed = pad_of(client.get(f"{base}/expenses", headers=HTML).text, "expense")
    assert " open>" not in closed and "nr-pad-error" not in closed and "autofocus" not in closed
    typed = {"category": "ביטוח מבנה", "amount": "12x", "vendor_id": str(vendor.id), "invoice_number": "INV-77", "invoice_date": "2026-11-30"}

    pad = refused(post(client, f"{base}/expenses", typed), "expense", "הסכום אינו תקין.")
    assert 'name="category" type="text" maxlength="60" list="cats" required value="ביטוח מבנה"' in pad
    assert 'name="amount" type="text" inputmode="decimal" required value="12x"' in pad
    assert f'<option value="{vendor.id}" selected>' in pad and 'value="INV-77"' in pad and 'value="2026-11-30"' in pad

    # no invoice at all; a file of a kind that is not accepted (the file has to be chosen again, and the page says so)
    pad = refused(post(client, f"{base}/expenses", {**typed, "amount": "120", "invoice_number": ""}), "expense",
                  "הוצאה נרשמת רק עם חשבונית: מספר חשבונית או קובץ.")
    assert 'required value="120"' in pad
    pad = refused(post(client, f"{base}/expenses", {**typed, "amount": "120"}, files={"file": ("virus.exe", b"MZ", "application/octet-stream")}),
                  "expense", "סוג הקובץ אינו נתמך. את קובץ החשבונית צריך לבחור שוב.")
    assert 'value="INV-77"' in pad
    refused(post(client, f"{base}/expenses", {**typed, "amount": "120", "category": " "}), "expense", "צריך לבחור או לכתוב קטגוריה.")
    refused(post(client, f"{base}/expenses", {**typed, "amount": "120", "invoice_date": "30/11"}), "expense", "תאריך החשבונית אינו תקין.")
    refused(post(client, f"{base}/expenses", {**typed, "amount": "120", "vendor_id": "999999"}), "expense",
            "הספק אינו ברשימת הספקים של הבניין.")
    fresh(db)
    assert db.scalar(select(m.Expense).where(m.Expense.building_id == building.id)) is None, "nothing was recorded"

    done = post(client, f"{base}/expenses", {**typed, "amount": "120"}, files={"file": ("inv.pdf", b"%PDF-1.4 invoice", "application/pdf")})
    assert done.status_code == 303
    fresh(db)
    expense = db.scalar(select(m.Expense).where(m.Expense.building_id == building.id))
    assert expense.amount_agorot == 12_000 and expense.invoice_file_path and expense.vendor_id == vendor.id
    assert str(expense.invoice_date) == "2026-11-30"


def test_refused_billing_forms_come_back_open_on_the_month_that_was_shown(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    unit = db.scalars(select(m.Unit).where(m.Unit.building_id == building.id).order_by(m.Unit.id)).all()[2]

    typed = {"unit_id": str(unit.id), "amount": "abc", "method": "bank_transfer", "received_on": "2026-11-20", "view": "2026-11"}
    pad = refused(post(client, f"{base}/billing/payments", typed), "payment", "הסכום אינו תקין.")
    assert f'<option value="{unit.id}" selected>' in pad and '<option value="bank_transfer" selected>' in pad
    assert 'required value="abc"' in pad and 'type="date" value="2026-11-20"' in pad
    page = post(client, f"{base}/billing/payments", typed).text
    assert "<h2 id=\"ch-h\">חיובי נובמבר 2026</h2>" in page, "the month that was on screen stays on screen"
    refused(post(client, f"{base}/billing/payments", {**typed, "amount": "100", "received_on": "2027-01-01"}), "payment",
            "תאריך התשלום אינו יכול להיות בעתיד.")
    refused(post(client, f"{base}/billing/payments", {**typed, "amount": "100", "method": "gold"}), "payment", "אמצעי התשלום אינו תקין.")
    refused(post(client, f"{base}/billing/payments", {**typed, "amount": "0"}), "payment", "הסכום חייב להיות גדול מאפס.")
    fresh(db)
    assert db.scalar(select(m.Payment).where(m.Payment.building_id == building.id)) is None

    special = {"description": "תיקון גג", "per_unit": "250", "period": "2026-12", "view": "2026-12"}
    pad = refused(post(client, f"{base}/billing/special-charge", special), "special",
                  "חיוב מיוחד דורש החלטת אסיפה כללית. יש לסמן שההחלטה התקבלה.")
    assert 'required value="תיקון גג"' in pad and 'required value="250"' in pad and '<option value="2026-12" selected>' in pad
    assert 'value="yes" required>' in pad, "the confirmation is never ticked for the user"
    pad = refused(post(client, f"{base}/billing/special-charge", {**special, "confirm": "yes", "per_unit": "-5"}), "special",
                  "הסכום חייב להיות גדול מאפס.")
    assert 'value="yes" required checked>' in pad
    refused(post(client, f"{base}/billing/special-charge", {**special, "confirm": "yes", "description": ""}), "special",
            "צריך לכתוב תיאור לחיוב המיוחד.")
    refused(post(client, f"{base}/billing/special-charge", {**special, "confirm": "yes", "period": ""}), "special", "צריך לבחור את חודש החיוב.")
    fresh(db)
    assert db.scalar(select(m.Charge).where(m.Charge.building_id == building.id, m.Charge.type == m.ChargeType.SPECIAL)) is None

    # the two small forms inside the tables: cancelling a charge, reversing a payment
    charge = db.scalar(select(m.Charge).where(m.Charge.building_id == building.id, m.Charge.period == "2026-11", m.Charge.unit_id == unit.id))
    pad = refused(post(client, f"{base}/billing/charges/{charge.id}/cancel", {"reason": "  "}), f"cancel-{charge.id}",
                  "כדי לבטל חיוב צריך לכתוב סיבה.")
    assert "<h2 id=\"ch-h\">חיובי נובמבר 2026</h2>" in post(client, f"{base}/billing/charges/{charge.id}/cancel", {"reason": ""}).text
    paid = post(client, f"{base}/billing/payments", {**typed, "amount": "350"})
    # the page that follows shows the month the payment belongs to, so the new line is on screen
    assert paid.status_code == 303 and paid.headers["location"] == f"{base}/billing?period=2026-11"
    assert '<option value="2026-10" selected>' in client.get(f"{base}/billing?period=2026-10", headers=HTML).text, \
        "a month without charges can still be shown and stays in the month chooser"
    fresh(db)
    payment = db.scalar(select(m.Payment).where(m.Payment.building_id == building.id))
    refused(post(client, f"{base}/billing/payments/{payment.id}/reverse", {"reason": "", "view": "2026-11"}), f"reverse-{payment.id}",
            "כדי לבטל תשלום צריך לכתוב סיבה (למשל: צ&#39;ק חזר).")
    assert post(client, f"{base}/billing/payments/{payment.id}/reverse", {"reason": "צ'ק חזר", "view": "2026-11"}).headers["location"] \
        == f"{base}/billing?period=2026-11"


def test_the_payment_form_of_the_unit_page_keeps_its_own_answer(client, db, world):  # noqa: F811
    """The same handler serves the form on the unit page (another area): what is refused there goes
    back to the unit with the reason (never the billing screen, never a bare error page)."""
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    unit = db.scalars(select(m.Unit).where(m.Unit.building_id == building.id).order_by(m.Unit.id)).first()
    bad = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": "abc", "method": "cheque", "back": "unit"})
    assert bad.status_code == 303 and bad.headers["location"] == f"{base}/units/{unit.id}"
    assert db.scalar(select(func.count()).select_from(m.Payment).where(m.Payment.unit_id == unit.id)) == 0
    late = post(client, f"{base}/billing/payments", {"unit_id": unit.id, "amount": "10", "method": "cheque", "back": "unit",
                                                     "received_on": "2027-02-01"})
    assert late.status_code == 303 and late.headers["location"] == f"{base}/units/{unit.id}"


def test_a_refused_upload_comes_back_open_with_the_type_title_and_unit(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    unit = db.scalars(select(m.Unit).where(m.Unit.building_id == building.id).order_by(m.Unit.id)).first()
    typed = {"doc_type": "land_registry_extract", "title": "נסח טאבו 2026", "unit_id": str(unit.id)}
    pad = refused(post(client, f"{base}/documents", typed), "document", "צריך לבחור קובץ להעלאה.")
    assert '<option value="land_registry_extract" selected>' in pad and 'value="נסח טאבו 2026"' in pad
    assert f'<option value="{unit.id}" selected>' in pad
    refused(post(client, f"{base}/documents", typed, files={"file": ("a.exe", b"MZ", "application/octet-stream")}), "document",
            "סוג הקובץ אינו נתמך. את הקובץ צריך לבחור שוב.")
    refused(post(client, f"{base}/documents", {**typed, "doc_type": "poem"}, files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}),
            "document", "סוג מסמך לא מוכר. את הקובץ צריך לבחור שוב.")
    fresh(db)
    assert db.scalar(select(m.Document).where(m.Document.building_id == building.id)) is None
    done = post(client, f"{base}/documents", typed, files={"file": ("nesach.pdf", b"%PDF-1.4 nesach", "application/pdf")})
    assert done.status_code == 303
    page = client.get(f"{base}/documents", headers=HTML).text
    assert "נסח טאבו 2026" in page and figure(page, 1, "מסמך בתיק הבניין")


# ---- vendors, documents, reports: quicker to work with --------------------------------------------
def test_vendor_phone_dials_and_documents_have_a_labelled_search_that_needs_no_script(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    page = scene_of(client.get(f"{base}/vendors", headers=HTML).text)
    for vendor in world["vendors"].values():
        assert re.search(rf'<a class="num" href="tel:{re.escape(vendor.phone_e164)}">[\d-]+</a>', page), vendor.name
    assert page.count('<section class="nr-pocket"') == len(world["vendors"])

    fresh(db)
    db.add(m.Document(building_id=building.id, doc_type="other", title="אישור משלוח", file_path="x/y.pdf", original_filename="y.pdf"))
    db.commit()
    docs = scene_of(client.get(f"{base}/documents", headers=HTML).text)
    # hidden until the script shows it: without a script the page is the plain, complete lists
    assert '<div class="nr-find" role="search" data-nr-find hidden>' in docs
    assert '<label for="doc-q">חיפוש במסמכים' in docs and '<input id="doc-q" type="search"' in docs
    assert '<label for="doc-kind">קלסר</label><select id="doc-kind">' in docs and 'role="status" data-nr-find-count' in docs
    assert docs.count("data-nr-item") == 1 and docs.count("data-nr-kind=") == 3 and "אישור משלוח" in docs
    script = (REPO / "app/static/nd/rest.js").read_text(encoding="utf-8")
    assert "box.hidden = false" in script and "data-nr-item" in script


def test_reports_keep_the_newest_as_covers_and_list_the_older_months_densely(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))

    def add(period: str, status, **more):
        db.add(m.MonthlyReport(building_id=building.id, period=period, status=status, **more))

    fresh(db)
    totals = {"income_agorot": 210_000, "expenses_agorot": 90_000, "bank_closing_agorot": 1_234_500}
    for month in range(6, 12):                                                     # six months: all of them covers
        add(f"2026-{month:02d}", m.ReportStatus.SENT, committee_pdf_path=f"r/{month}c.pdf", residents_pdf_path=f"r/{month}r.pdf",
            totals_json=totals)
    db.commit()
    page = scene_of(client.get(f"{base}/reports", headers=HTML).text)
    assert page.count('<li class="nr-scene nr-cover ') == 6 and "nr-index" not in page

    fresh(db)
    add("2026-05", m.ReportStatus.SENT, committee_pdf_path="r/5c.pdf", residents_pdf_path="r/5r.pdf", totals_json=totals)
    add("2026-04", m.ReportStatus.BLOCKED, totals_json={"blocked": True, "gaps": [{"kind": "difference", "text": "הפרש של 12.00 ₪"}]})
    db.commit()
    page = scene_of(client.get(f"{base}/reports", headers=HTML).text)
    assert page.count('<li class="nr-scene nr-cover ') == 3, "the three newest stay as covers"
    covers, index = page.split('<div class="nr-scene nr-index">', 1)
    for name in ("נובמבר 2026", "אוקטובר 2026", "ספטמבר 2026"):
        assert f"<strong>{name}</strong>" in covers and name not in index.split("</table>", 1)[0]
    table = index.split("</table>", 1)[0]
    assert 'חודשים קודמים <span class="muted">(<span class="num">5</span>)</span>' in index
    assert table.count("<tr class=") == 5 and "אפריל 2026" in table and "אוגוסט 2026" in table
    assert "2,100.00" in table and "12,345.00" in table
    assert "פער אחד מונע את הסגירה" in table and "הפרש של 12.00 ₪" in table and f'href="{base}/bank"' in table
    # every download link is still on the page, whichever form the month takes
    ids = [r.id for r in db.scalars(select(m.MonthlyReport).where(m.MonthlyReport.building_id == building.id,
                                                                  m.MonthlyReport.status == m.ReportStatus.SENT))]
    assert len(ids) == 7
    for report_id in ids:
        assert f'href="{base}/reports/{report_id}/committee.pdf"' in page and f'href="{base}/reports/{report_id}/residents.pdf"' in page


def test_rest_stylesheet_follows_the_frame_prints_the_data_and_keeps_text_readable():
    raw = (REPO / "app/static/nd/rest.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
    # the frame rule: the root fills <main>, pads itself with the frame's variables and paints its own surface
    root = re.search(r"\n\.nd-rest\{\n  --nr-ink:.*?\n\}", css, flags=re.S).group(0)
    for part in ("margin:0;max-width:none;border:0;border-radius:0;box-shadow:none;",
                 "padding:var(--nd-top,16px) max(var(--nd-gutter,14px),calc((100% - 1180px)/2)) var(--nd-foot,40px);",
                 "background:var(--nr-surface-day);"):
        assert part in root, part
    assert css.count("background:var(--nr-surface-night);") == 2          # the OS scheme, and the theme the user chose
    # a dark scheme of the system never overrides a light theme chosen in the app
    for block in re.findall(r"@media \(prefers-color-scheme:dark\)\{(.*?)\}\}", css, flags=re.S):
        for selector in re.findall(r"([^{}]+)\{", block):
            assert ':root:not([data-theme="light"])' in selector, selector
    assert "position:fixed" not in css and "position:sticky" not in css
    # the smallest text is 12px
    for size in re.findall(r"(?<![\d.])(\d*\.\d+)rem", css):
        assert float(size) >= .75, size
    assert not re.search(r"font(?:-size)?:[^;{}]*\b(?:[0-9]|1[01])(?:\.\d+)?px", css)
    # print: no scenery, no forms, and tables stay tables
    printed = css[css.index("@media print{"):]
    for part in ("background:none!important", "box-shadow:none!important", "color:#000!important",
                 ".nd-rest form,", ".nd-rest .nr-table{display:table!important", "display:table-cell!important"):
        assert part in printed, part
