"""MorningInvoices: the real InvoiceProvider on Morning (Green Invoice) REST API (plan 5.1).
Issues the COMPANY's tax invoice to a building's committee for the management fee, and
nothing else: residents' receipts are produced by the system itself in the committee's name.
Loaded only with PROVIDER_MODE=live.

    POST {base}/account/token   {"id": MORNING_API_ID, "secret": MORNING_API_SECRET}  -> {"token", "expires"}
    POST {base}/documents       type 305 (tax invoice), prices sent INCLUDING VAT       -> {"id", "number", "url": {"origin"}}
    GET  <url.origin>           the PDF, copied into file storage (company_invoices/)

No duplicate invoices (open issue 10 of docs/wp3-handoff.md). Morning's API has no
idempotency key that we could confirm, so the adapter keeps its own ledger: right after
Morning answers, the issued document is written to the `jobs` table in a transaction of its
own, keyed by a hash of the customer and the lines. If the caller's transaction fails after
that and the job runs again, the same lines return the stored document instead of a second
invoice. A legitimately identical invoice (same customer, same lines) therefore needs a
different line description: the billing job puts the period in it.

NOT VERIFIED without an account: field names were written from Morning's public API
reference as remembered and from its developer portal summary (see 08-golive/runbook.md);
run one invoice in Morning's sandbox before the first real one.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time

from sqlalchemy import select

from app.adapters import _http
from app.adapters._http import HttpTransport, ProviderError
from app.adapters.base import InvoiceCustomer, InvoiceLine, IssuedDoc
from app.core.config import get_settings

log = logging.getLogger(__name__)
DOC_TYPE_TAX_INVOICE = 305
INCOME_VAT_INCLUDED = 1                 # income[].vatType: the price already includes VAT
_LEDGER = "morning_invoice"


def _amount(agorot: int) -> float:
    return round(agorot / 100, 2)


def invoice_key(customer: InvoiceCustomer, lines: list[InvoiceLine]) -> str:
    raw = json.dumps([customer.name, customer.tax_id or "",
                      [[line.description, line.quantity, line.unit_price_agorot, line.vat_rate_pct] for line in lines]],
                     ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


class MorningInvoices:
    def __init__(self, transport: HttpTransport | None = None) -> None:
        self.transport = transport or _http.default_transport()
        self._token: str | None = None
        self._token_until = 0.0
        self._lock = threading.Lock()

    def _base(self) -> str:
        return get_settings().MORNING_API_BASE.rstrip("/")

    def _bearer(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_until - 60:
                return self._token
            s = get_settings()
            if not s.MORNING_API_ID or not s.MORNING_API_SECRET:
                raise ProviderError("Morning is not configured: MORNING_API_ID and MORNING_API_SECRET are required")
            body, headers = _http.json_body({"id": s.MORNING_API_ID, "secret": s.MORNING_API_SECRET})
            response = self.transport.request("POST", f"{self._base()}/account/token", headers=headers, body=body)
            data = response.json()
            if not response.ok or not isinstance(data, dict) or not data.get("token"):
                raise ProviderError("Morning refused the API key", status=response.status,
                                    code=str((data or {}).get("errorCode") or "") or None)
            self._token = str(data["token"])
            expires = data.get("expires")
            self._token_until = float(expires) if isinstance(expires, (int, float)) and expires > time.time() \
                else time.time() + 30 * 60
            return self._token

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        body, headers = _http.json_body(payload) if payload is not None else (None, {})
        response = self.transport.request(method, f"{self._base()}{path}", body=body,
                                          headers={**headers, "Authorization": f"Bearer {self._bearer()}"})
        data = response.json()
        if not response.ok or not isinstance(data, dict) or data.get("errorCode"):
            message = str((data or {}).get("errorMessage") or f"HTTP {response.status}")[:300] if isinstance(data, dict) else ""
            raise ProviderError(f"Morning {path} failed: {message}", status=response.status,
                                code=str(data.get("errorCode")) if isinstance(data, dict) and data.get("errorCode") else None)
        return data

    def issue_tax_invoice(self, customer: InvoiceCustomer, lines: list[InvoiceLine]) -> IssuedDoc:
        if not lines:
            raise ValueError("an invoice needs at least one line")
        key = invoice_key(customer, lines)
        stored = _load(key)
        if stored is not None:
            log.info("Morning invoice %s was already issued for these lines; returning it", stored.number)
            return stored
        total = vat = 0
        income = []
        for line in lines:
            line_total = round(line.quantity * line.unit_price_agorot)
            total += line_total
            vat += round(line_total * line.vat_rate_pct / (100 + line.vat_rate_pct))
            income.append({"description": line.description[:250], "quantity": line.quantity,
                           "price": _amount(line.unit_price_agorot), "currency": "ILS", "vatType": INCOME_VAT_INCLUDED})
        client: dict = {"name": customer.name, "add": False}
        if customer.address:
            client["address"] = customer.address
        if customer.tax_id:
            client["taxId"] = customer.tax_id
        if customer.email:
            client["emails"] = [customer.email]
        if customer.phone:
            client["phone"] = customer.phone
        data = self._request("POST", "/documents", {
            "type": DOC_TYPE_TAX_INVOICE, "lang": "he", "currency": "ILS", "vatType": 0, "signed": True, "rounding": False,
            "description": lines[0].description[:250], "client": client, "income": income})
        if not data.get("id") or data.get("number") is None:
            raise ProviderError("Morning answered without a document id / number")
        if isinstance(data.get("amount"), (int, float)) and round(data["amount"] * 100) != total:
            log.warning("Morning invoice %s: Morning's total %s differs from ours %s", data.get("number"), data["amount"], total / 100)
        doc = IssuedDoc(provider_doc_id=str(data["id"]), number=int(data["number"]), pdf_path="",
                        total_agorot=total, vat_agorot=vat)
        _store(key, doc)                                 # before the PDF: the invoice exists from this moment
        doc.pdf_path = self._save_pdf(data, doc)
        _store(key, doc)
        return doc

    def _save_pdf(self, data: dict, doc: IssuedDoc) -> str:
        from app.core import files

        url = (data.get("url") or {}).get("origin") or (data.get("url") or {}).get("he")
        if not url:
            return ""
        try:
            response = self.transport.request("GET", str(url), timeout=60.0)
            if not response.ok or not response.body.startswith(b"%PDF"):
                raise ProviderError(f"invoice PDF: HTTP {response.status}", status=response.status)
            return files.get_storage().save(f"company_invoices/morning-{doc.number}.pdf", response.body)
        except Exception:  # noqa: BLE001 - the invoice was issued; the PDF can be fetched again from Morning
            log.exception("could not download the PDF of Morning invoice %s", doc.number)
            return ""


def _load(key: str) -> IssuedDoc | None:
    from app.core import db
    from app.core.models import Job

    with db.session_scope() as session:
        row = session.scalar(select(Job).where(Job.run_key == f"{_LEDGER}:{key}"))
        if row is None or not row.error:
            return None
        try:
            return IssuedDoc(**json.loads(row.error))
        except (TypeError, ValueError):
            return None


def _store(key: str, doc: IssuedDoc) -> None:
    from app.core import db
    from app.core.models import Job, JobStatus
    from app.core.timeutil import utcnow

    try:
        with db.session_scope() as session:
            row = session.scalar(select(Job).where(Job.run_key == f"{_LEDGER}:{key}"))
            if row is None:
                row = Job(name=_LEDGER, run_key=f"{_LEDGER}:{key}", status=JobStatus.DONE, started_at=utcnow())
                session.add(row)
            row.finished_at, row.error = utcnow(), json.dumps(doc.__dict__)
    except Exception:  # noqa: BLE001
        log.exception("could not store Morning invoice %s in the idempotency ledger", doc.number)
