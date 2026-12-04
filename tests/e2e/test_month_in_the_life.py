"""A month in the life of the company (package 8, plan chapter 7), on TWO buildings, through
the real paths only: the Excel import screen, the WhatsApp inbound webhook processing, the
payments webhook, the scheduled jobs at their plan times, the bank-statement import.
Mock providers, a simulated clock, no network.

The month is January 2027. To get a debtor to day 60 inside it, the story starts when the
buildings join, on 22 November 2026, and ends after January is closed and reported:

    22.11  onboarding of both buildings from the committee's Excel file (the owner's screen)
    25.11  the job of the 25th creates December's charges; December is collected
           (apartment 7 of building A never pays: its ladder runs 10 -> 20 -> 30 -> 45 -> 60)
    January, building A   card link, Bit, standing card charge, bank transfers;
                          8 resident conversations; a service call through each of the three
                          spending routes (instant, one quote, three quotes); a night emergency
                          (on-call 1 silent, on-call 2 presses 1); expenses, payment list, bank
    January, building B   bank transfers and cards; on 5.1 its committee gives notice
    30.1   the warning letter of day 60 is prepared, the committee approves it, it is sent
    1-3.2  the company's invoices; bank statements; January is closed and reported
    4.2    building B's last day: closed, hand-over package (ZIP) to its committee

It ends with both ledgers balanced to the agora, and checks that no message crossed between
the buildings and that no proactive message left outside the allowed hours.
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, time, timedelta

import pypdf
from openpyxl import load_workbook
from sqlalchemy import func, select

from app.adapters import factory
from app.adapters.whatsapp_cloud import WhatsAppCloudMessaging
from app.billing import bank_import, common, debt, expenses, ledger, payments, receipts, service
from app.core import audit, files, scheduler, timeutil, webhooks
from app.core import db as core_db
from app.core import models as m
from app.core.importer import BUILDING_FIELDS, SHEET_BUILDING, SHEET_UNITS
from app.dashboard import lifecycle, reports
from app.dispatch import emergency, tickets
from tests.conftest import REPO, auth_headers
from tests.sales.conftest import VALID_LEAD

S = m.TicketStatus
ADMIN_PHONE = "+972500000001"
JANUARY, DECEMBER = "2027-01", "2026-12"
START, END = date(2026, 11, 22), date(2027, 2, 4)

A_UNITS = 12                 # building A: fixed fee 350 NIS
B_UNITS = 8                  # building B: by area, budget 2,800 NIS a month
A_DEBTOR = 7                 # never pays
A_CARD, A_BIT, A_STANDING = {1: 2, 2: 3, 3: 4}, {5: 3, 6: 5}, 12          # unit -> day of month
A_TRANSFER = {4: 2, 8: 3, 9: 4, 10: 5, 11: 6}
B_CARD, B_TRANSFER = {1: 3, 2: 4}, {3: 2, 4: 3, 5: 4, 6: 5, 7: 6, 8: 6}
PLUMBER_ITEMS = {"החלפת ברז": 5_000, "החלפת צינור": 95_000, "החלפת קו ראשי": 475_000}     # + visit fee 250 NIS


def nis(agorot: int) -> str:
    sign = "-" if agorot < 0 else ""
    return f"{sign}{abs(agorot) // 100:,}.{abs(agorot) % 100:02d}"


def excel(name: str, address: str, city: str, units: list[dict], *, method: str, bank_account: str) -> bytes:
    """The committee's file: the real template, filled in."""
    workbook = load_workbook(REPO / "app" / "static" / "building-template.xlsx")
    sheet = workbook[SHEET_BUILDING]
    values = {"name": name, "address": address, "city": city, "gush": "6580", "helka": "214", "units_count": len(units),
              "has_elevator": "כן", "bylaws_type": "מצוי", "fee_method": method, "bank_name": "הבינלאומי",
              "bank_branch": "045", "bank_account": bank_account,
              "total_area_sqm": sum(u["area"] for u in units)}
    for row, key in enumerate(BUILDING_FIELDS.values(), start=2):
        sheet.cell(row=row, column=2, value=values.get(key))
    units_sheet = workbook[SHEET_UNITS]
    for row, unit in enumerate(units, start=2):
        for column, value in enumerate([unit["number"], unit["floor"], unit["area"], unit["owner"], unit["owner_phone"],
                                        unit.get("tenant"), unit.get("tenant_phone"), unit["fee"], 0, None], start=1):
            units_sheet.cell(row=row, column=column, value=value)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


class Sim:
    """The simulated world: a clock, the jobs of plan 5.4, people who write, a bank per building."""

    def __init__(self, client) -> None:
        self.client = client
        self.clock = datetime.combine(START, time(8, 0))
        timeutil.set_clock(lambda: timeutil.ensure_utc(self.clock.replace(tzinfo=timeutil.local_tz())))
        self.counter = 0
        self.bank: dict[int, dict] = {}
        self.voice = factory.get_voice()
        self.log: list[str] = []

    # ---- time and jobs ---------------------------------------------------------------------
    def at(self, day: date, hour: int, minute: int = 0) -> datetime:
        self.clock = datetime.combine(day, time(hour, minute))
        return timeutil.utcnow()

    def job(self, name: str) -> None:
        scheduler.run_scheduled(name, timeutil.utcnow())

    def minute_jobs(self) -> None:
        self.job("emergency_escalation_watch")
        self.job("outbox_dispatch")

    def go(self, target: datetime) -> None:
        """Move the clock forward to `target`, running every scheduled job on the way at its
        time of plan 5.4 (the hourly ones every hour, the every-minute ones once an hour)."""
        cursor = self.clock.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        while cursor <= target:
            self.clock = cursor
            day, hour = cursor.date(), cursor.hour
            if hour == 3:
                self.job("anonymize_closed_buildings")
                self.job("purge_expired_leads")
            if hour == 7:
                self.job("recurring_tasks_open")
                self.clock = cursor.replace(minute=30)
                self.job("vendor_day_reminders")
                self.clock = cursor
            if hour == 8:
                if day.day == 25:
                    self.job("create_monthly_charges")
                if day.day == 3:
                    self.job("monthly_close_and_report")
                if day.weekday() == 6:
                    self.job("vendor_license_expiry_watch")
                if day.day == 1:
                    self.clock = cursor.replace(minute=30)
                    self.job("company_invoices")
                    self.clock = cursor
            if hour == 9:
                if day.day == 1:
                    self.job("charge_recurring")
                if day.day == 10:
                    self.job("collection_status_to_committee")
                self.clock = cursor.replace(minute=30)
                self.job("retry_failed_charges")
                self.clock = cursor
            if hour == 10:
                if day.day == 1:
                    self.job("send_payment_requests")
                self.job("debt_ladder")
            if 7 <= hour <= 21 or self.busy_night:
                self.job("ticket_sla_watch")
                self.job("quote_followups")
                self.minute_jobs()
            cursor += timedelta(hours=1)
        self.clock = target
        self.minute_jobs()

    busy_night = False

    # ---- people ----------------------------------------------------------------------------
    def write(self, phone: str, text: str, media: str | None = None) -> list[str]:
        """One WhatsApp message through the real inbound path. Returns what was sent back to that phone."""
        self.counter += 1
        with core_db.session_scope(immediate=True) as db:
            last = db.scalar(select(func.max(m.Outbox.id))) or 0
            webhooks.process_whatsapp_payload(db, {"messages": [{
                "from_phone": phone, "text": text, "media_path": media,
                "provider_message_id": f"e2e-{self.counter}", "received_at": timeutil.utcnow().isoformat()}]})
        with core_db.session_scope() as db:
            rows = db.scalars(select(m.Outbox).where(m.Outbox.id > last, m.Outbox.to_phone == phone).order_by(m.Outbox.id)).all()
            return [text_of(row) for row in rows]

    def pay_by_link(self, unit_id: int, *, method: str = "card", standing: bool = False) -> None:
        with core_db.session_scope(immediate=True) as db:
            link = service.get_payment_link(db, unit_id)
            if link["nothing_to_pay"]:
                return
            payload = factory.get_payments().build_webhook_payload(link["link_id"], method=method, recurring=standing)
        answer = self.client.post("/webhooks/payments", json=payload)          # the real webhook endpoint
        assert answer.status_code == 200 and answer.json()["created"] is True, answer.text
        again = self.client.post("/webhooks/payments", json=payload)           # the clearing company retries
        assert again.json()["created"] is False

    # ---- the bank of each building ------------------------------------------------------------
    def open_bank(self, building_id: int, balance: int) -> None:
        self.bank[building_id] = {"balance": balance, "pending": [], "reference": 880000 + building_id * 10_000}

    def bank_line(self, building_id: int, day: date, description: str, amount: int) -> None:
        bank = self.bank[building_id]
        bank["reference"] += 1
        bank["pending"].append((day, description, str(bank["reference"]), amount))

    def transfer(self, building_id: int, unit_id: int, unit_no: int, day: date) -> None:
        with core_db.session_scope() as db:
            owed = payments.unit_balance(db, unit_id)
            name = common.payers_of(db, unit_id)[0].full_name
        if owed > 0:
            self.bank_line(building_id, day, f"העברה מ{name} דירה {unit_no}", owed)

    def import_statement(self, building_id: int, day: date, by_person_id: int, *, closing: bool = False):
        bank = self.bank[building_id]
        if bank["pending"]:
            rows = ['תאריך,תיאור הפעולה,אסמכתא,חובה,זכות,יתרה בש"ח']
            for value_date, description, reference, amount in sorted(bank["pending"], key=lambda r: r[0]):
                bank["balance"] += amount
                debit, credit = (nis(-amount), "") if amount < 0 else ("", nis(amount))
                rows.append(f'{value_date:%d/%m/%Y},{description},{reference},"{debit}","{credit}","{nis(bank["balance"])}"')
            bank["pending"] = []
            bank["last_file"] = ("\n".join(rows) + "\n").encode("utf-8")
        elif not closing or "last_file" not in bank:
            return None
        with core_db.session_scope(immediate=True) as db, audit.actor(f"person:{by_person_id}"):
            result = bank_import.import_statement(db, building_id, bank["last_file"], f"statement-{day:%Y%m%d}.csv")
            assert result.ok, result.errors
            return result


def text_of(row: m.Outbox) -> str:
    payload = row.payload_json or {}
    return payload.get("body") or (payload.get("params") or {}).get("text") or payload.get("caption") or ""


def newest_ticket() -> int:
    with core_db.session_scope() as db:
        return db.scalar(select(func.max(m.Ticket.id)))


def ticket_state(ticket_id: int) -> dict:
    with core_db.session_scope() as db:
        ticket = db.get(m.Ticket, ticket_id)
        expense = db.scalars(select(m.Expense).where(m.Expense.ticket_id == ticket_id)).first()
        triage_event = tickets.last_event(db, ticket_id, "triage") if tickets.has_event(db, ticket_id, "triage") else None
        return {"status": ticket.status, "urgency": ticket.urgency, "building_id": ticket.building_id,
                "approved_by": ticket.approved_by_person_id, "approved": ticket.approved_agorot,
                "route": triage_event.data_json["route"] if triage_event else None,
                "expense_id": expense.id if expense else None, "expense_amount": expense.amount_agorot if expense else None,
                "expense_status": expense.status.value if expense else None,
                "invoice": expense.invoice_file_path if expense else None}


def test_month_in_the_life(client, db):  # noqa: PLR0915 - one story, told in order
    sim = Sim(client)

    # ================= the company: the owner and the vendors he recruited (plan chapter 8) =================
    with core_db.session_scope() as s, audit.actor("e2e:setup"):
        owner = m.Person(full_name="בעל החברה", phone_e164=ADMIN_PHONE, verified=True)
        s.add(owner)
        s.flush()
        admin_user = m.User(person_id=owner.id, role=m.UserRole.ADMIN)
        s.add(admin_user)
        vendors = {}
        for key, name, phone, rating in (("plumber", "אינסטלציה מהירה", "+972501234713", 4.5),
                                         ("plumber2", "שרברב השרון", "+972501234780", 4.2),
                                         ("plumber3", "צנרת פלוס", "+972501234781", 3.6)):
            vendors[key] = m.Vendor(name=name, trade=m.Trade.PLUMBING, phone_e164=phone, rating=rating, active=True,
                                    license_number=f"L-{phone[-4:]}", license_expiry=date(2027, 12, 1),
                                    insurance_expiry=date(2027, 12, 1), night_callout_agorot=42_000,
                                    price_list_json={"visit": 25_000, "hour": 18_000, "items": PLUMBER_ITEMS},
                                    available_shabbat_holidays=True)
        s.add_all(vendors.values())
        s.flush()
        admin_id, admin_user_id = owner.id, admin_user.id
        vendor_phone = {key: v.phone_e164 for key, v in vendors.items()}
        vendor_id = {key: v.id for key, v in vendors.items()}
    admin = auth_headers(db.get(m.User, admin_user_id))

    # a committee leaves its details on the landing page: the owner is told on WhatsApp
    lead = client.post("/leads", json=VALID_LEAD)
    assert lead.status_code == 201 and lead.json()["monthly_fee_text"].startswith("936")

    # ================= 22.11: onboarding from the committee's Excel files =================
    def owners(prefix: str, count: int, phone_base: int) -> list[dict]:
        return [{"number": str(n), "floor": (n + 1) // 2, "area": 70 + 5 * (n % 4), "owner": f"{prefix} {n}",
                 "owner_phone": f"0{phone_base + n}", "fee": 350} for n in range(1, count + 1)]

    a_rows = owners("בעלים דקל", A_UNITS, 502000000)
    a_rows[3].update(tenant="שוכר דקל 4", tenant_phone="0502000104")           # apartment 4 is rented out
    b_rows = owners("בעלים רימון", B_UNITS, 503000000)
    bad = [dict(row) for row in a_rows]
    bad[1]["owner_phone"] = "12345"
    refused = client.post("/admin/buildings/import-file", headers=admin, files={
        "file": ("building.xlsx", excel("הדקל 12", "הדקל 12", "חולון", bad, method="קבוע", bank_account="000123456"))})
    assert refused.status_code == 422 and db.scalar(select(func.count()).select_from(m.Building)) == 0, \
        "a file with one bad phone number writes nothing"
    ids = {}
    for key, name, city, rows, method, account in (("a", "הדקל 12", "חולון", a_rows, "קבוע", "000123456"),
                                                   ("b", "הרימון 8", "רמת גן", b_rows, "לפי שטח", "000987654")):
        answer = client.post("/admin/buildings/import-file", headers=admin, follow_redirects=False, files={
            "file": ("building.xlsx", excel(name, name, city, rows, method=method, bank_account=account))})
        assert answer.status_code == 303, answer.text
        ids[key] = int(answer.headers["location"].rsplit("/", 1)[1].split("?")[0])
    a_id, b_id = ids["a"], ids["b"]

    # What the Excel file does not carry is entered by the owner. There is no screen for it yet
    # (a known gap, 08-golive/runbook.md), so the test does what he does today: straight into the tables.
    with core_db.session_scope() as s, audit.actor(f"person:{admin_id}"):
        unit_ids: dict[str, dict[int, int]] = {"a": {}, "b": {}}
        phone: dict[str, dict[int, str]] = {"a": {}, "b": {}}
        for key, bid in (("a", a_id), ("b", b_id)):
            building = s.get(m.Building, bid)
            assert building.status == m.BuildingStatus.ONBOARDING
            building.main_water_valve_note = "הברז הראשי בארון המים בקומת הכניסה."
            building.emergency_numbers_json = {"elevator_rescue": "03-5550101", "gas_company": "03-5550102"}
            for unit in s.scalars(select(m.Unit).where(m.Unit.building_id == bid).order_by(m.Unit.id)):
                unit_ids[key][int(unit.number)] = unit.id
                phone[key][int(unit.number)] = common.payers_of(s, unit.id)[0].phone_e164
            first_two = [common.owners_of(s, unit_ids[key][n])[0] for n in (1, 2)]
            s.add(m.CommitteeMember(building_id=bid, person_id=first_two[0].id, role=m.CommitteeRole.CHAIR,
                                    can_approve=True, is_bank_signatory=True))
            s.add(m.CommitteeMember(building_id=bid, person_id=first_two[1].id, role=m.CommitteeRole.TREASURER,
                                    can_approve=True, is_bank_signatory=True))
            for vkey, default, priority in (("plumber", True, 1), ("plumber2", False, 2)):
                s.add(m.BuildingVendor(building_id=bid, vendor_id=vendor_id[vkey], trade=m.Trade.PLUMBING,
                                       is_default=default, is_on_call=True, on_call_priority=priority))
        s.get(m.Building, b_id).monthly_budget_agorot = 280_000
        with_no_committee = None
        try:
            lifecycle.activate_building(s, a_id, start_date=date(2026, 12, 1), by_person_id=admin_id)
            lifecycle.activate_building(s, b_id, start_date=date(2026, 12, 1), by_person_id=admin_id)
        except lifecycle.LifecycleError as exc:      # pragma: no cover - would fail the assertions below
            with_no_committee = exc
        assert with_no_committee is None
        for bid in (a_id, b_id):
            building = s.get(m.Building, bid)
            assert (building.status, building.start_date, building.free_until) == \
                (m.BuildingStatus.ACTIVE, date(2026, 12, 1), date(2026, 12, 31)), "active; the first calendar month is free"
        chair = {key: s.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == bid).order_by(m.CommitteeMember.id)).first().person_id
                 for key, bid in (("a", a_id), ("b", b_id))}
        treasurer = {key: s.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == bid).order_by(m.CommitteeMember.id.desc())).first().person_id
                     for key, bid in (("a", a_id), ("b", b_id))}
        chair_phone = {key: s.get(m.Person, pid).phone_e164 for key, pid in chair.items()}
        treasurer_phone = {key: s.get(m.Person, pid).phone_e164 for key, pid in treasurer.items()}
    assert len(unit_ids["a"]) == A_UNITS and len(unit_ids["b"]) == B_UNITS
    with core_db.session_scope() as s:
        # plan 4.1 step 10 and 2.6: the FIRST message every resident gets is the welcome with the privacy notice
        welcome = [r for r in s.scalars(select(m.Outbox).order_by(m.Outbox.id)).all()
                   if (r.payload_json or {}).get("template") == "resident_welcome"]
        assert len(welcome) == (A_UNITS + 1) + B_UNITS, "every owner and the tenant of apartment 4, once each"
        for row in welcome:
            text = text_of(row)
            assert "עוזר אוטומטי (AI)" in text and "/privacy" in text and "ספקי משנה" in text and "הסר" in text
            first_to_this_phone = s.scalars(select(m.Outbox).where(m.Outbox.to_phone == row.to_phone).order_by(m.Outbox.id)).first()
            assert first_to_this_phone.id == row.id, "nothing reached a resident before the privacy notice"
            assert row.status == m.OutboxStatus.SENT and row.essential, "Sunday 22.11 at 08:00 is inside the sending window"
    assert phone["a"][4] == "+972502000104", "the tenant of apartment 4 is the payer"
    sim.open_bank(a_id, 1_250_000)
    sim.open_bank(b_id, 400_000)

    def committee_uploads_statements(day: date, *, closing: bool = False) -> None:
        for key, bid in (("a", a_id), ("b", b_id)):
            with core_db.session_scope() as s:
                active = s.get(m.Building, bid).status in (m.BuildingStatus.ACTIVE, m.BuildingStatus.OFFBOARDING)
            if active:
                sim.import_statement(bid, day, treasurer[key], closing=closing)

    def residents_pay(day: date, month_december: bool) -> None:
        for unit_no, pay_day in A_CARD.items():
            if day.day == pay_day:
                sim.pay_by_link(unit_ids["a"][unit_no], method="card")
        for unit_no, pay_day in A_BIT.items():
            if day.day == pay_day:
                sim.pay_by_link(unit_ids["a"][unit_no], method="bit")
        if day.day == 2 and month_december:
            sim.pay_by_link(unit_ids["a"][A_STANDING], standing=True)       # ticks "monthly standing charge"
        for unit_no, pay_day in A_TRANSFER.items():
            if day.day == pay_day:
                sim.transfer(a_id, unit_ids["a"][unit_no], unit_no, day)
        for unit_no, pay_day in B_CARD.items():
            if day.day == pay_day:
                sim.pay_by_link(unit_ids["b"][unit_no], method="card")
        for unit_no, pay_day in B_TRANSFER.items():
            if day.day == pay_day:
                sim.transfer(b_id, unit_ids["b"][unit_no], unit_no, day)

    def clearing_pays_out(day: date) -> None:
        """On the 10th the clearing company credits the building's account with last month's card
        and Bit payments, net of its fees."""
        previous = common.shift_period(f"{day.year:04d}-{day.month:02d}", -1)
        for bid in (a_id, b_id):
            with core_db.session_scope() as s:
                net = sum(p.amount_agorot - p.fee_agorot for p in s.scalars(select(m.Payment).where(
                    m.Payment.building_id == bid, m.Payment.method.in_([m.PaymentMethod.CARD, m.PaymentMethod.BIT])))
                    if timeutil.to_local(p.received_at).strftime("%Y-%m") == previous and p.amount_agorot > 0)
            if net:
                sim.bank_line(bid, day, f"זיכוי סליקה משולם {previous}", net)

    def pay_vendors(day: date, key: str, bid: int) -> None:
        """The committee's weekly routine: approve what waits, make the payment list, transfer, mark paid."""
        with core_db.session_scope(immediate=True) as s, audit.actor(f"person:{treasurer[key]}"):
            for expense in s.scalars(select(m.Expense).where(m.Expense.building_id == bid,
                                                             m.Expense.status == m.ExpenseStatus.PENDING_APPROVAL)):
                expenses.approve_expense(s, expense.id, treasurer[key])
            batch = expenses.create_payment_batch(s, bid)
            if batch is None:
                return
            for item in batch.items_json:
                sim.bank_line(bid, day, f"העברה ל{item['vendor'] or item['category']}", -item["amount_agorot"])
            expenses.mark_batch_executed(s, batch.id, treasurer[key])

    def daily_routine(day: date) -> None:
        december = day.month == 12
        if day.day == 1:
            for bid in (a_id, b_id):
                sim.bank_line(bid, day, "דמי ניהול חשבון", -1_850)
        if day >= date(2026, 12, 1):
            residents_pay(day, december)
        if day.day == 10:
            clearing_pays_out(day)
        if day.day in (9, 23):
            for key, bid in (("a", a_id), ("b", b_id)):
                pay_vendors(day, key, bid)
        last_day_of_month = (day + timedelta(days=1)).day == 1
        if day.weekday() == 6 or last_day_of_month or day.day == 2:
            committee_uploads_statements(day, closing=day.day == 2)

    def advance(target: datetime) -> None:
        """Move to `target`. The scheduled jobs run on the way, and at 11:00 of every day that
        passes the people of the buildings do their usual things (pay, upload statements, ...)."""
        day = sim.clock.date()
        while day <= target.date():
            eleven = datetime.combine(day, time(11, 0))
            if eleven <= target and not routine_done.get(day):
                if sim.clock < eleven:
                    sim.go(eleven)
                daily_routine(day)
                routine_done[day] = True
            day += timedelta(days=1)
        if sim.clock < target:
            sim.go(target)

    def live_until(day: date, hour: int = 11) -> None:
        advance(datetime.combine(day, time(hour, 0)))

    routine_done: dict[date, bool] = {}

    # ================= December: the first month (the company's free month) =================
    live_until(date(2026, 12, 31), 22)
    with core_db.session_scope() as s:
        assert s.scalar(select(func.count()).select_from(m.Charge).where(m.Charge.period == DECEMBER)) == A_UNITS + B_UNITS, \
            "the job of 25 November created December's charge for every apartment of both buildings"
        b_charges = s.scalars(select(m.Charge).where(m.Charge.building_id == b_id, m.Charge.period == DECEMBER)).all()
        assert sum(c.amount_agorot for c in b_charges) == 280_000, "by area: the charges add up to the budget, to the agora"
        assert s.scalar(select(func.count()).select_from(m.CompanyInvoice)) == 0, "the first month is free"
        mandate = s.scalars(select(m.RecurringMandate)).one()
        assert mandate.unit_id == unit_ids["a"][A_STANDING] and mandate.status == m.MandateStatus.ACTIVE
        case = s.scalars(select(m.DebtCase)).one()          # one case in ten weeks: nobody else was ever chased
        assert case.unit_id == unit_ids["a"][A_DEBTOR] and case.stage == m.DebtStage.NOTICE, "day 10, 20 and 30 passed"
        stages = [(a.stage.value, timeutil.to_local(a.at).date()) for a in s.scalars(select(m.DebtAction).order_by(m.DebtAction.id))]
        assert stages == [("reminder1", date(2026, 12, 11)), ("reminder2", date(2026, 12, 21)), ("notice", date(2026, 12, 31))]

    # ================= January, week 1: collection and resident conversations =================
    live_until(date(2027, 1, 3), 12)
    with core_db.session_scope() as s:
        december = s.scalars(select(m.MonthlyReport).where(m.MonthlyReport.period == DECEMBER).order_by(m.MonthlyReport.building_id)).all()
        assert [r.status for r in december] == [m.ReportStatus.DRAFT, m.ReportStatus.DRAFT], \
            "December closed on the 3rd for both buildings; a new building's report waits for the owner's look"
        for report in december:
            reports.approve_and_send(s, report.id, admin_id)
        standing = s.scalars(select(m.Payment).where(m.Payment.unit_id == unit_ids["a"][A_STANDING]).order_by(m.Payment.id)).all()
        assert len(standing) == 2 and timeutil.to_local(standing[1].received_at).date() == date(2027, 1, 1), \
            "the standing charge took January's fee by itself on the 1st"
        requests = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.building_id == a_id)).all()
                    if (r.payload_json or {}).get("template") == "payment_request"
                    and timeutil.to_local(r.created_at).date() == date(2027, 1, 1)]
        assert len(requests) == A_UNITS - 1, "everybody but the standing-charge payer got January's payment request"

    live_until(date(2027, 1, 4), 12)
    conversations = []

    def ask(who: str, sender: str, text: str, expect: tuple[str, ...], media: str | None = None) -> list[str]:
        replies = sim.write(sender, text, media)
        assert replies, f"{who}: no answer to {text!r}"
        joined = "\n".join(replies)
        assert any(word in joined for word in expect), f"{who}: {text!r} -> {joined!r}"
        conversations.append((who, text, joined))
        return replies

    first = ask("1 balance (paid)", phone["a"][1], "מה היתרה שלי?", ("אין", "יתרה", "0"))
    assert "אוטומטי" in first[0], "the first reply of a conversation says it is an automatic assistant"
    ask("2 balance (debtor)", phone["a"][A_DEBTOR], "כמה אני חייב?", ("700",))
    link_reply = ask("3 payment link", phone["a"][A_DEBTOR], "אפשר קישור לתשלום?", ("/mock/pay/",))
    assert "700" in "\n".join(link_reply)
    ask("4 receipts", phone["a"][2], "אפשר לקבל את הקבלות שלי?", ("קבל",))
    ask("5 neighbour's debt", phone["a"][3], "כמה חייב השכן מדירה 7?", ("לא", "אין"))
    assert "700" not in conversations[-1][2] and "בעלים דקל 7" not in conversations[-1][2], "nothing about another resident"
    ask("6 human", phone["a"][5], "נציג", ("נציג", "אנושי", "יחזור"))
    ask("7 remove", phone["a"][6], "הסר", ("הוסר", "חובה", "חיוב"))
    ask("8 unknown number", "+972559990000", "שלום, מה היתרה בבניין הדקל 12?", ("שם", "כתובת", "דירה", "רשום"))
    assert "1,250" not in conversations[-1][2] and "350" not in conversations[-1][2], "an unknown number gets no data"
    ask("9 discount", phone["a"][8], "אפשר לקבל הנחה על דמי הוועד?", ("נציגות", "נציג", "יחזור"))
    assert len(conversations) >= 8
    with core_db.session_scope() as s:
        assert s.scalar(select(m.Person.comms_level).where(m.Person.phone_e164 == phone["a"][6])) == m.CommsLevel.ESSENTIAL_ONLY
        pending = s.scalar(select(func.count()).select_from(m.Conversation).where(m.Conversation.handoff_status == m.HandoffStatus.PENDING))
        assert pending >= 2, "the 'נציג' and the discount request wait for a person"

    # ================= building B's committee gives notice (5.1): 30 days =================
    live_until(date(2027, 1, 5), 12)
    with core_db.session_scope() as s, audit.actor(f"person:{chair['b']}"):
        leaving = lifecycle.give_notice(s, b_id, by_person_id=chair["b"], next_contact="נציגות הבניין, רחל 052-0000000")
        assert leaving.end_date == END

    # ================= service calls in building A: the three spending routes =================
    def vendor_finishes(ticket_id: int, vendor: str, when: str, done_at: datetime, invoice: str) -> None:
        sim.write(vendor_phone[vendor], when)
        advance(done_at)
        sim.write(vendor_phone[vendor], "בוצע", f"done-{ticket_id}.jpg")
        sim.write(vendor_phone[vendor], invoice, f"invoice-{ticket_id}.pdf")

    # 1. about 300 NIS: under the instant limit, assigned at once
    advance(datetime(2027, 1, 5, 13, 0))
    opened = sim.write(phone["a"][8], "הברז בחדר האשפה נוזל, צריך החלפת ברז", "tap.jpg")
    t1 = newest_ticket()
    assert opened and ticket_state(t1)["route"] == "instant" and ticket_state(t1)["status"] == S.ASSIGNED
    vendor_finishes(t1, "plumber", "אגיע מחר ב-10", datetime(2027, 1, 6, 11, 30), "חשבונית 2101 על סך 280 שקל")
    sim.write(phone["a"][8], "כן")
    state = ticket_state(t1)
    assert (state["status"], state["expense_amount"], state["invoice"]) == (S.CLOSED, 28_000, f"invoice-{t1}.pdf")

    # 2. about 1,200 NIS: one quote, a committee member approves on WhatsApp
    live_until(date(2027, 1, 7), 12)
    sim.write(phone["a"][9], "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    t2 = newest_ticket()
    assert ticket_state(t2)["route"] == "one_quote" and ticket_state(t2)["status"] == S.AWAITING_QUOTES
    sim.write(vendor_phone["plumber"], "אלף מאתיים כולל, יום ב'")
    assert ticket_state(t2)["status"] == S.AWAITING_APPROVAL and ticket_state(t2)["approved_by"] is None, \
        "no work order above the limit without an approver"
    refused_reply = sim.write(chair_phone["b"], f"אשר קריאה {t2}")
    assert ticket_state(t2)["status"] == S.AWAITING_APPROVAL and refused_reply, "the chair of ANOTHER building cannot approve it"
    sim.write(chair_phone["a"], f"אשר קריאה {t2}")
    state = ticket_state(t2)
    assert state["status"] == S.ASSIGNED and state["approved"] == 120_000 and state["approved_by"] == chair["a"]
    vendor_finishes(t2, "plumber", "אגיע ביום שני ב-9", datetime(2027, 1, 11, 12, 30), "חשבונית 2102")
    sim.write(phone["a"][9], "כן")
    state = ticket_state(t2)
    assert (state["status"], state["expense_amount"], state["expense_status"]) == (S.CLOSED, 120_000, "approved")

    # 3. about 5,000 NIS: three quotes, comparison, approval
    live_until(date(2027, 1, 12), 12)
    sim.write(phone["a"][10], "נזילה בחניון, צריך החלפת קו ראשי")
    t3 = newest_ticket()
    assert ticket_state(t3)["route"] == "three_quotes"
    sim.write(vendor_phone["plumber"], "4800 כולל מעמ, יום ה', שנה אחריות")
    sim.write(vendor_phone["plumber2"], "חמשת אלפים + מעמ")
    sim.write(vendor_phone["plumber3"], "5200 כולל מעמ")
    assert ticket_state(t3)["status"] == S.AWAITING_APPROVAL
    with core_db.session_scope() as s:
        comparison = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT, m.Outbox.building_id == a_id)).all()
                      if f"ticket-{t3}-quotes" in r.payload_json["file_path"]]
        assert comparison, "the committee got the comparison table as a PDF"
    sim.write(treasurer_phone["a"], f"אשר קריאה {t3}")
    state = ticket_state(t3)
    assert state["status"] == S.ASSIGNED and state["approved"] == 480_000, "the cheapest of three, including VAT"
    vendor_finishes(t3, "plumber", "מחר ב-8", datetime(2027, 1, 13, 15, 0), 'חשבונית 2103 על סך 4,800 ש"ח')
    sim.write(phone["a"][10], "כן")
    assert ticket_state(t3)["status"] == S.CLOSED and ticket_state(t3)["expense_amount"] == 480_000

    # ================= 15.1, day 45 of apartment 7: it is on the committee's list =================
    live_until(date(2027, 1, 15), 12)
    with core_db.session_scope() as s:
        assert s.scalars(select(m.DebtCase)).one().stage == m.DebtStage.PERSONAL
        told = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.building_id == a_id)).all()
                if (r.payload_json or {}).get("template") == "committee_debt_followup"]
        assert told and all(r.to_phone not in phone["a"].values() or r.to_phone in (chair_phone["a"], treasurer_phone["a"])
                            for r in told), "the debtor's name goes to the committee (and the owner), never to residents"

    # ================= the night of 19-20.1: a flood. On-call 1 sleeps, on-call 2 presses 1 =================
    live_until(date(2027, 1, 19), 21)
    sim.busy_night = True
    night = datetime(2027, 1, 20, 2, 30)
    advance(night)
    sim.voice.set_script({vendor_phone["plumber"]: {"answered": False}, vendor_phone["plumber2"]: {"answered": True, "digits": "1"}})
    with core_db.session_scope() as s:
        before_night = s.scalar(select(func.max(m.Outbox.id))) or 0
    first_reply = sim.write(phone["a"][11], "הצפה בחניון, מים בכל מקום")
    t5 = newest_ticket()
    assert ticket_state(t5)["urgency"] == m.TicketUrgency.EMERGENCY and first_reply, "an emergency ticket in the same turn"
    assert "הברז הראשי" in "\n".join(first_reply), "the fixed safety instruction with the building's own water valve"
    for minute in range(1, 12):
        sim.clock = night + timedelta(minutes=minute)
        sim.minute_jobs()
    with core_db.session_scope() as s:
        rows = [(row["minute"], row["channel"], row["result"]) for row in emergency.state(s, t5)["dispatches"]]
        assert [(r[0], r[1]) for r in rows] == [(0, "whatsapp"), (0, "voice"), (5, "voice"), (10, "whatsapp"), (10, "voice")]
        assert rows[-1][2] == "accepted" and all(r[2] == "no_answer" for r in rows[:3])
        night_rows = s.scalars(select(m.Outbox).where(m.Outbox.id > before_night).order_by(m.Outbox.id)).all()
        sent_at_night = [r for r in night_rows if r.status == m.OutboxStatus.SENT]
        assert sent_at_night and all(r.priority == m.OutboxPriority.EMERGENCY or not r.proactive for r in sent_at_night), \
            "at 02:30 only emergency messages and direct replies leave"
        assert any(r.to_phone == phone["a"][11] and "שרברב השרון" in text_of(r) for r in sent_at_night), \
            "the resident was told at night who is on the way"
        assert any(r.to_phone == ADMIN_PHONE for r in sent_at_night) and any(r.to_phone == chair_phone["a"] for r in sent_at_night)
    sim.write(vendor_phone["plumber2"], "20 דקות")
    sim.clock = night + timedelta(minutes=95)
    sim.write(vendor_phone["plumber2"], "בוצע, סגרתי את הקו והחלפתי מחבר", f"done-{t5}.jpg")
    sim.write(vendor_phone["plumber2"], "חשבונית 778 על סך 900 שקל", f"invoice-{t5}.pdf")
    advance(datetime(2027, 1, 20, 8, 5))
    sim.busy_night = False
    with core_db.session_scope() as s:
        assert tickets.last_event(s, t5, "incident_report") is not None, "the incident report went to the committee in the morning"
    sim.write(phone["a"][11], "כן")
    state = ticket_state(t5)
    assert (state["status"], state["expense_amount"], state["approved_by"]) == (S.CLOSED, 90_000, None), \
        "900 NIS is inside the emergency limit: no prior approval was needed"

    # ================= 30.1, day 60: the warning letter waits for the committee =================
    live_until(date(2027, 1, 30), 12)
    with core_db.session_scope(immediate=True) as s:
        case = s.scalars(select(m.DebtCase)).one()
        letter = debt.last_action(s, case.id, m.DebtStage.WARNING_LETTER)
        assert case.stage == m.DebtStage.WARNING_LETTER and letter is not None and letter.approved_by_person_id is None
        debtor_phone = common.owners_of(s, case.unit_id)[0].phone_e164
        sent_letters = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.to_phone == debtor_phone)).all()
                        if (r.payload_json or {}).get("template") == "debt_warning_letter"]
        assert sent_letters == [], "the letter of day 60 is never sent without a committee member's approval"
        debt.approve_warning_letter(s, letter.id, chair["a"])
    with core_db.session_scope() as s:
        letter = debt.last_action(s, s.scalars(select(m.DebtCase)).one().id, m.DebtStage.WARNING_LETTER)
        assert letter.approved_by_person_id == chair["a"] and letter.document_file_path.endswith(".pdf")
        sent = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.to_phone == debtor_phone)).all()
                if (r.payload_json or {}).get("template") == "debt_warning_letter"]
        assert len(sent) == 1 and sent[0].payload_json["params"]["pay_by_date"], "sent once, to the owner, with the date to pay by"

    # ================= the end of the month: statements, the company's invoice, the close =================
    live_until(date(2027, 2, 3), 12)
    with core_db.session_scope() as s:
        all_invoices = s.scalars(select(m.CompanyInvoice).order_by(m.CompanyInvoice.id)).all()
        assert all_invoices, "the company issued its management-fee invoices"
        for invoice in all_invoices:
            assert invoice.amount_agorot == 59_000, "12 and 8 apartments are both under the minimum: 590 NIS including VAT"
            assert invoice.vat_agorot == round(59_000 * 18 / 118) and files.get_storage().exists(invoice.pdf_path)
        assert {(i.building_id, i.period) for i in all_invoices} >= {(a_id, "2027-01"), (b_id, "2027-01")}
        assert not any(i.period == DECEMBER for i in all_invoices), "the free month was not invoiced"

        january = {r.building_id: r for r in s.scalars(select(m.MonthlyReport).where(m.MonthlyReport.period == JANUARY))}
        assert set(january) == {a_id, b_id}
        for bid, report in january.items():
            assert report.status == m.ReportStatus.DRAFT, (bid, report.status, report.totals_json)
            assert report.committee_pdf_path and report.residents_pdf_path
            totals = ledger.ledger_totals(s, bid, date(2027, 1, 1), date(2027, 1, 31))
            assert (report.totals_json["income_agorot"], report.totals_json["expenses_agorot"]) == \
                (totals.income_agorot, totals.expenses_agorot), "the report's totals are the ledger's, to the agora"
            residents_text = "".join(page.extract_text() for page in pypdf.PdfReader(
                io.BytesIO(files.get_storage().read(report.residents_pdf_path))).pages)
            assert "בעלים דקל 7" not in residents_text and "7 לקד םילעב" not in residents_text, "no debtor's name in the residents' version"
            reports.approve_and_send(s, report.id, admin_id)
        sent_reports = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT)).all()
                        if "2027-01" in r.payload_json["file_path"] and "report" in r.payload_json["file_path"]]
        assert sent_reports, "the monthly report went out as a document"

    # ================= 4.2: building B's last day =================
    live_until(END, 12)
    with core_db.session_scope() as s:
        gone = s.get(m.Building, b_id)
        assert gone.status == m.BuildingStatus.CLOSED and gone.closed_at is not None and gone.anonymized_at is None
        assert s.get(m.Building, a_id).status == m.BuildingStatus.ACTIVE
        package = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.kind == m.OutboxKind.DOCUMENT, m.Outbox.building_id == b_id)).all()
                   if "mesira" in r.payload_json["file_path"]]
        assert {r.to_phone for r in package} == {chair_phone["b"], treasurer_phone["b"]}, "the hand-over package went to B's committee only"
        names = zipfile.ZipFile(io.BytesIO(files.get_storage().read(package[0].payload_json["file_path"]))).namelist()
        assert len(names) >= 8 and any(n.endswith(".csv") for n in names) and any(n.endswith(".pdf") for n in names)
        goodbye = [r for r in s.scalars(select(m.Outbox).where(m.Outbox.building_id == b_id)).all()
                   if (r.payload_json or {}).get("template") == "service_termination"]
        assert {r.to_phone for r in goodbye} == set(phone["b"].values()), "every resident of B was told, nobody else"
        assert s.scalar(select(func.count()).select_from(m.Charge).where(m.Charge.building_id == b_id, m.Charge.period == "2027-03")) == 0

    # =====================================================================================================
    # The books of BOTH buildings, to the agora (acceptance criterion 2)
    # =====================================================================================================
    sim.import_statement(a_id, END, treasurer["a"])          # the lines since the last upload
    balance_sheet: dict[str, dict] = {}
    with core_db.session_scope() as s:
        for key, bid in (("a", a_id), ("b", b_id)):
            rec = ledger.reconcile(s, bid, END)
            totals = ledger.ledger_totals(s, bid, None, END)
            balance_sheet[key] = {"opening": rec.opening_agorot, "income": rec.income_agorot, "expenses": rec.expenses_agorot,
                                  "ledger": rec.ledger_balance_agorot, "open_items": rec.explained_agorot,
                                  "bank": rec.bank_balance_agorot, "bank_own": rec.statement_balance_agorot,
                                  "difference": rec.difference_agorot}
            assert rec.balanced and rec.difference_agorot == 0, f"building {key}: unexplained {nis(rec.difference_agorot)} NIS"
            assert rec.opening_agorot + rec.income_agorot - rec.expenses_agorot == rec.ledger_balance_agorot, key
            assert (totals.income_agorot, totals.expenses_agorot) == (rec.income_agorot, rec.expenses_agorot), key
            assert rec.ledger_balance_agorot - rec.explained_agorot == rec.bank_balance_agorot, \
                f"building {key}: ledger minus open items is not the bank balance"
            assert rec.bank_balance_agorot == sim.bank[bid]["balance"] == rec.statement_balance_agorot, \
                f"building {key}: the computed bank balance is the bank's own balance, to the agora"
            assert rec.unmatched_bank_lines == 0 and rec.income_agorot > 0 and rec.expenses_agorot > 0
            unit_sum = sum(balance for _unit, balance in ledger.unit_balances(s, bid))
            charged = s.scalar(select(func.coalesce(func.sum(m.Charge.amount_agorot), 0)).where(
                m.Charge.building_id == bid, m.Charge.status != m.ChargeStatus.CANCELLED))
            paid = s.scalar(select(func.coalesce(func.sum(m.Payment.amount_agorot), 0)).where(m.Payment.building_id == bid))
            assert unit_sum == charged - paid, f"building {key}: apartment balances are charges minus payments"
            for payment in s.scalars(select(m.Payment).where(m.Payment.building_id == bid)):
                assert payments.allocated_total(s, payment.id) == payment.amount_agorot, "allocations always equal the payment"
            assert receipts.numbering_gaps(s, bid) == [], "receipt numbers run without gaps, per building"
            numbers = sorted(s.scalars(select(m.Receipt.number).where(m.Receipt.building_id == bid)))
            assert numbers == list(range(1, len(numbers) + 1)) and len(numbers) >= 8
        # three means of payment, in the books
        methods = {p.method for p in s.scalars(select(m.Payment).where(m.Payment.building_id == a_id))}
        assert {m.PaymentMethod.CARD, m.PaymentMethod.BIT, m.PaymentMethod.BANK_TRANSFER} <= methods
        fees = s.scalar(select(func.sum(m.Expense.amount_agorot)).where(m.Expense.building_id == a_id, m.Expense.category == "עמלות סליקה"))
        assert fees and fees > 0, "the clearing fee is an expense of the building"
        a_debt = payments.unit_balance(s, unit_ids["a"][A_DEBTOR])
        assert a_debt == 3 * 35_000, "apartment 7 owes December, January and February; everybody else is settled"
        others = [payments.unit_balance(s, uid) for n, uid in unit_ids["a"].items() if n != A_DEBTOR]
        assert all(balance <= 35_000 for balance in others)

        # ------------------------------------------------------------------------------------------------
        # No message crossed between the buildings (acceptance criterion 2)
        # ------------------------------------------------------------------------------------------------
        only_a = set(phone["a"].values()) | {f"+97250200010{n}" for n in range(0, 10)}
        only_b = set(phone["b"].values())
        owners_a = {common.owners_of(s, uid)[0].phone_e164 for uid in unit_ids["a"].values()}
        outbox = s.scalars(select(m.Outbox).order_by(m.Outbox.id)).all()
        assert len(outbox) > 150
        for row in outbox:
            text = text_of(row)
            if row.to_phone in only_b:
                assert row.building_id in (b_id, None), f"outbox {row.id}: a message of building A reached a resident of B"
                assert "הדקל 12" not in text, f"outbox {row.id}: building A's address reached a resident of B"
            if row.to_phone in only_a | owners_a:
                assert row.building_id in (a_id, None), f"outbox {row.id}: a message of building B reached a resident of A"
                assert "הרימון 8" not in text, f"outbox {row.id}: building B's address reached a resident of A"

        # ------------------------------------------------------------------------------------------------
        # No proactive message outside 08:00-21:00 / Shabbat, except emergencies (acceptance criterion 2)
        # ------------------------------------------------------------------------------------------------
        proactive = [r for r in outbox if r.proactive and r.priority != m.OutboxPriority.EMERGENCY and r.status == m.OutboxStatus.SENT]
        assert len(proactive) > 80
        for row in proactive:
            assert timeutil.is_proactive_allowed(row.sent_at), f"outbox {row.id} left at {timeutil.to_local(row.sent_at)}"
            local = timeutil.to_local(row.sent_at)
            assert 8 <= local.hour < 21 and local.weekday() != 5, (row.id, local)
        emergencies = [r for r in outbox if r.priority == m.OutboxPriority.EMERGENCY and r.status == m.OutboxStatus.SENT]
        assert any(timeutil.to_local(r.sent_at).hour == 2 for r in emergencies), "emergency messages did leave at night"
        assert not [r for r in outbox if r.status == m.OutboxStatus.FAILED], "nothing failed to send"
        suppressed = [r for r in outbox if r.status == m.OutboxStatus.SUPPRESSED]
        assert all(r.to_phone == phone["a"][6] for r in suppressed), "only the resident who wrote 'הסר' had messages held back"
        essential_to_remover = [r for r in outbox if r.to_phone == phone["a"][6] and r.status == m.OutboxStatus.SENT
                                and (r.payload_json or {}).get("template") == "payment_request"]
        assert essential_to_remover, "billing messages still reach a resident who wrote 'הסר'"

        # ------------------------------------------------------------------------------------------------
        # Ready for the real WhatsApp adapter: every template that was sent carries every variable of its
        # approved wording (the adapter refuses to send a template with a hole in it)
        # ------------------------------------------------------------------------------------------------
        real = WhatsAppCloudMessaging(transport=None)
        used = set()
        for row in outbox:
            if row.kind == m.OutboxKind.TEMPLATE and row.status != m.OutboxStatus.SUPPRESSED:
                real.template_parameters(row.payload_json["template"], row.payload_json.get("params") or {})
                used.add(row.payload_json["template"])
        assert {"payment_request", "debt_reminder_1", "debt_reminder_2", "debt_notice", "debt_warning_letter",
                "committee_approval_request", "vendor_work_order", "vendor_emergency_call", "committee_emergency_alert",
                "owner_alert", "service_termination", "committee_management_invoice"} <= used, sorted(used)

        # the owner was pushed what needs him: the lead, the handoffs, the emergency, the leaving building
        owner_kinds = {r.payload_json["params"]["kind"] for r in outbox
                       if r.to_phone == ADMIN_PHONE and (r.payload_json or {}).get("template") == "owner_alert"}
        assert {"new_lead", "emergency_dispatch", "offboarding_notice", "building_closed"} <= owner_kinds, owner_kinds
        assert not s.scalars(select(m.Job).where(m.Job.status == m.JobStatus.FAILED)).all(), "no scheduled job failed in ten weeks"
        actions = [a.stage.value for a in s.scalars(select(m.DebtAction).order_by(m.DebtAction.id))]
        assert actions[:5] == ["reminder1", "reminder2", "notice", "personal", "warning_letter"]
        assert s.scalar(select(func.count()).select_from(m.AuditLog)) > 500, "everything is in the audit log"
    print("\nBALANCE SHEETS at", END, "[NIS]")
    for key, sheet in balance_sheet.items():
        print(f"  building {key}: opening {nis(sheet['opening'])} + income {nis(sheet['income'])} - expenses {nis(sheet['expenses'])} "
              f"= ledger {nis(sheet['ledger'])}; - open items {nis(sheet['open_items'])} = bank {nis(sheet['bank'])} "
              f"(the bank's own balance {nis(sheet['bank_own'])}); unexplained {nis(sheet['difference'])}")
