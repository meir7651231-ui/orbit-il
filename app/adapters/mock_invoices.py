"""MockInvoices: issues a numbered local PDF instead of calling Morning.

Numbers run from 1001 with no gaps (var/mock_invoices.json). The PDF is stored under
company_invoices/ in file storage and marked clearly as a demo document.
"""
from __future__ import annotations

from html import escape

from app.adapters import _state
from app.adapters.base import InvoiceCustomer, InvoiceLine, IssuedDoc
from app.core.config import get_settings
from app.core.timeutil import format_date, local_today

STATE_FILE = "mock_invoices.json"
FIRST_NUMBER = 1001


def _ils(agorot: int) -> str:
    return f"{agorot / 100:,.2f}"


class MockInvoices:
    def issue_tax_invoice(self, customer: InvoiceCustomer, lines: list[InvoiceLine]) -> IssuedDoc:
        if not lines:
            raise ValueError("an invoice needs at least one line")
        from app.core import documents, files

        with _state.lock():
            data = _state.load(STATE_FILE, {"last_number": FIRST_NUMBER - 1})
            number = int(data["last_number"]) + 1
            data["last_number"] = number
            _state.save(STATE_FILE, data)

        total = 0
        vat = 0
        rows = []
        for line in lines:
            line_total = round(line.quantity * line.unit_price_agorot)
            line_vat = round(line_total * line.vat_rate_pct / (100 + line.vat_rate_pct))
            total += line_total
            vat += line_vat
            rows.append(f"<tr><td>{escape(line.description)}</td><td>{line.quantity:g}</td>"
                        f"<td>{_ils(line.unit_price_agorot)}</td><td>{_ils(line_total)}</td></tr>")
        brand = escape(get_settings().BRAND_NAME)
        body = f"""
        <h1>חשבונית מס מספר {number}</h1>
        <p><strong>דוגמה בלבד (מצב mock): אינה מסמך חשבונאי.</strong></p>
        <p>מאת: {brand}<br>תאריך: {format_date(local_today())}</p>
        <p>לכבוד: {escape(customer.name)}<br>{escape(customer.address)}</p>
        <table><thead><tr><th>תיאור</th><th>כמות</th><th>מחיר ליחידה (₪, כולל מע"מ)</th><th>סה"כ (₪)</th></tr></thead>
        <tbody>{''.join(rows)}</tbody></table>
        <p>סה"כ לפני מע"מ: {_ils(total - vat)} ₪<br>מע"מ: {_ils(vat)} ₪<br>
        <strong>סה"כ לתשלום: {_ils(total)} ₪</strong></p>
        """
        pdf = documents.html_to_pdf(body, title=f"חשבונית מס {number}")
        key = files.get_storage().save(f"company_invoices/mock-invoice-{number}.pdf", pdf)
        return IssuedDoc(provider_doc_id=f"mockinv_{number}", number=number, pdf_path=key,
                         total_agorot=total, vat_agorot=vat)
