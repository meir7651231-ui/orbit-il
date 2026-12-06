"""The committee pages of the "rest" area in the new design (vendors, expenses, billing,
payment lists, documents, reports, export): the one figure the design added to a handler,
the empty states, and the rules every page of the area must keep (one scoped root, a strict
Content-Security-Policy with nothing inline)."""
from __future__ import annotations

import re

from app.billing import expenses
from tests.conftest import fresh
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
