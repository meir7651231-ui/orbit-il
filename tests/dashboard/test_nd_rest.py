"""The committee pages of the "rest" area in the new design (vendors, expenses, billing,
payment lists, documents, reports, export): the one figure the design added to a handler,
the empty states, and the rules every page of the area must keep (one scoped root, a strict
Content-Security-Policy with nothing inline)."""
from __future__ import annotations

import re

from app.billing import expenses
from app.dashboard import alerts
from tests.conftest import REPO, auth_headers, fresh
from tests.dashboard.conftest import HTML, login
from tests.dashboard.test_screens import phone_of, world  # noqa: F401  (pytest fixture)

PAGES = {"vendors": "vendors", "expenses": "expenses", "billing": "billing", "payment-batches": "batches",
         "documents": "documents", "reports": "reports", "export": "export"}


def test_expenses_page_counts_what_waits_for_approval_and_what_has_no_invoice(client, db, world):  # noqa: F811
    building, base = world["building"], world["base"]
    login(client, phone_of(world["chair"]))
    empty = client.get(f"{base}/expenses", headers=HTML).text
    assert "עוד לא נרשמו הוצאות." in empty
    assert re.search(r'<b class="num">0</b><span>ממתינות לאישור</span>', empty) and "סכום הממתינות" not in empty
    assert '<div class="nr-spike" aria-hidden="true"></div>' in empty            # nothing on the spike

    fresh(db)
    expenses.record_expense(db, building.id, category="חשמל", amount_agorot=30_000, invoice_number="E-1")
    expenses.record_expense(db, building.id, category="גינון", amount_agorot=12_050, invoice_number="G-2")
    expenses.record_expense(db, building.id, category="שונות", amount_agorot=5_000)
    db.commit()
    page = client.get(f"{base}/expenses", headers=HTML).text
    assert re.search(r'<b class="num">3</b><span>ממתינות לאישור</span>', page)
    assert re.search(r'<b class="num">470\.50 <small>₪</small></b><span>סכום הממתינות</span>', page)
    assert re.search(r'<b class="num">1</b><span>בלי חשבונית</span>', page)
    assert page.count('<tr class="nr-wait">') == 3 and page.count("<i></i>") == 3     # one slip for each
    assert page.count("אישור ההוצאה</button>") == 3


def test_rest_pages_have_one_scoped_root_and_nothing_inline(client, db, world):  # noqa: F811
    base = world["base"]
    login(client, phone_of(world["chair"]))
    for path, modifier in PAGES.items():
        response = client.get(f"{base}/{path}", headers=HTML)
        assert response.status_code == 200, path
        main = response.text.split('<main id="main">', 1)[1].split("</main>", 1)[0]
        assert main.count('class="nd-rest nd-rest--') == 1 and f'class="nd-rest nd-rest--{modifier}"' in main, path
        assert not re.search(r"<style|<script|\sstyle=|\son[a-z]+=", main), path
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
    assert "/admin/buildings/" not in client.get(f"{base}/vendors", headers=HTML).text.split('<main id="main">', 1)[1]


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
