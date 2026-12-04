"""Demo data: building "הדקל 12" with 24 units, 30 persons, 6 vendors and 3 months of
history (charges, payments, receipts, expenses, bank lines, tickets, one debtor).

    make seed                         # migrate + seed (does nothing if the demo exists)
    python scripts/seed_demo.py --reset   # wipe ALL data and seed again

Everything is invented: names, phones (050-12345xx), bank account. The data is written
directly as rows; the business rules that will normally create it belong to packages 3-5.
"""
from __future__ import annotations

import argparse
import random
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select

from app.core import audit
from app.core import models as m
from app.core.db import create_all, drop_all, session_scope
from app.core.timeutil import local_to_utc, local_today, utcnow

DEMO_NAME = "הדקל 12"
ADMIN_PHONE = "+972500000001"
DEMO_RESIDENT_PHONE = "+972501234567"      # unit 1 owner and committee chair

OWNER_NAMES = [
    "דנה לוי", "יוסי כהן", "מיכל אברהם", "אבי מזרחי", "רונית פרץ", "משה ביטון", "שירה דהן", "אלון פרידמן",
    "נועה אזולאי", "איתן גולן", "תמר שפירא", "עומר חדד", "יעל רוזנברג", "גיא אוחיון", "הילה קפלן", "רון מלכה",
    "ליאת וקנין", "עידו ברק", "אורית סויסה", "ניר שלום", "קרן אלון", "דוד טל", "סיגל נחום",
]
TENANT_NAMES = ["עדי שחר", "בר זיו", "טל הראל", "מאיה רגב", "יונתן שגיא", "שני אורן"]
TENANT_UNITS = [4, 9, 13, 16, 19, 22]
VENDORS = [
    ("מבריק שירותי ניקיון", m.Trade.CLEANING, False, None),
    ("גן ירוק גינון", m.Trade.GARDENING, False, None),
    ("מעליות הצפון", m.Trade.ELEVATOR, True, 45_000),
    ("אינסטלציה מהירה", m.Trade.PLUMBING, True, 40_000),
    ("אור חשמל", m.Trade.ELECTRIC, True, 42_000),
    ("המנעולן של השכונה", m.Trade.LOCKSMITH, True, 35_000),
]
MONTHLY_FEE = 35_000


def month_start(d: date, back: int) -> date:
    year, month = d.year, d.month - back
    while month <= 0:
        year, month = year - 1, month + 12
    return date(year, month, 1)


def at(d: date, hour: int = 10) -> datetime:
    return local_to_utc(d, time(hour, 0))


def seed() -> dict:
    rng = random.Random(12)
    today = local_today()
    periods = [month_start(today, back) for back in (3, 2, 1)]

    with session_scope() as db, audit.actor("seed"):
        building = m.Building(
            name=DEMO_NAME, address="הדקל 12", city="רעננה", gush="6580", helka="214", units_count=24,
            has_elevator=True, bylaws_type=m.BylawsType.STANDARD, fee_method=m.FeeMethod.FIXED,
            bank_name="הבנק הבינלאומי (דמו)", bank_branch="045", bank_account="000123456",
            payment_provider_account_ref="mock-account-hadekel-12",
            main_water_valve_note="הברז הראשי נמצא בארון המים בקומת הכניסה, מימין לדלת חדר האשפה.",
            emergency_numbers_json={"elevator_rescue": "03-5550101", "gas_company": "03-5550102",
                                    "fire": "102", "ambulance": "101", "police": "100"},
            status=m.BuildingStatus.ACTIVE, start_date=periods[0], free_until=periods[0] + timedelta(days=30),
        )
        db.add(building)
        db.flush()

        # ---- people and units -------------------------------------------------
        owners = []
        for index, name in enumerate(OWNER_NAMES):
            phone = DEMO_RESIDENT_PHONE if index == 0 else f"+9725012345{index + 10:02d}"
            owners.append(m.Person(full_name=name, phone_e164=phone, verified=True, whatsapp_opt_in_at=at(periods[0])))
        tenants = [m.Person(full_name=name, phone_e164=f"+9725012346{index + 10:02d}", verified=True,
                            whatsapp_opt_in_at=at(periods[0])) for index, name in enumerate(TENANT_NAMES)]
        admin = m.Person(full_name="בעל החברה (דמו)", phone_e164=ADMIN_PHONE, verified=True)
        db.add_all(owners + tenants + [admin])
        db.flush()

        units = []
        for number in range(1, 25):
            floor = (number - 1) // 4 + 1
            unit = m.Unit(building_id=building.id, number=str(number), floor=floor,
                          area_sqm=float(rng.choice([72, 80, 85, 92, 98, 105])), monthly_fee_agorot=MONTHLY_FEE)
            units.append(unit)
        db.add_all(units)
        db.flush()
        owner_of: dict[int, m.Person] = {}
        payer_of: dict[int, m.Person] = {}
        for unit in units:
            number = int(unit.number)
            owner = owners[0] if number <= 2 else owners[number - 2]      # the first owner has two units
            owner_of[unit.id] = owner
            tenant = tenants[TENANT_UNITS.index(number)] if number in TENANT_UNITS else None
            db.add(m.UnitPerson(unit_id=unit.id, person_id=owner.id, role=m.UnitRole.OWNER,
                                is_payer=tenant is None, from_date=periods[0]))
            if tenant is not None:
                db.add(m.UnitPerson(unit_id=unit.id, person_id=tenant.id, role=m.UnitRole.TENANT,
                                    is_payer=True, from_date=periods[0]))
            payer_of[unit.id] = tenant or owner

        chair, treasurer, member = owners[0], owners[4], owners[10]
        db.add_all([
            m.CommitteeMember(building_id=building.id, person_id=chair.id, role=m.CommitteeRole.CHAIR,
                              can_approve=True, is_bank_signatory=True),
            m.CommitteeMember(building_id=building.id, person_id=treasurer.id, role=m.CommitteeRole.TREASURER,
                              can_approve=True, is_bank_signatory=True),
            m.CommitteeMember(building_id=building.id, person_id=member.id, role=m.CommitteeRole.MEMBER,
                              can_approve=False, is_bank_signatory=False),
            m.User(person_id=admin.id, role=m.UserRole.ADMIN),
            m.User(person_id=chair.id, role=m.UserRole.COMMITTEE),
            m.User(person_id=treasurer.id, role=m.UserRole.COMMITTEE),
            m.User(person_id=owners[7].id, role=m.UserRole.OWNER_VIEWER),
        ])

        # ---- assembly and agreements --------------------------------------------
        for_units = [u for u in units if int(u.number) not in (6, 11, 17, 21)]
        total_area = sum(u.area_sqm for u in units)
        share = round(sum(u.area_sqm for u in for_units) / total_area * 100, 2)
        assembly_day = periods[0] - timedelta(days=20)
        assembly = m.AssemblyResolution(
            building_id=building.id, held_at=at(assembly_day, 20), subject="התקשרות עם חברת ניהול ובחירת נציגות",
            votes_for_units_json=[{"unit_id": u.id, "present": "self" if u in for_units else "absent",
                                   "vote": "for" if u in for_units else None} for u in units],
            share_for_pct=share, required_pct=66.67, passed=share >= 66.67)
        db.add(assembly)
        db.flush()
        db.add_all([
            m.Agreement(building_id=building.id, type=m.AgreementType.MANAGEMENT, version="1.0",
                        signed_by_person_id=chair.id, signed_at=at(assembly_day + timedelta(days=3)),
                        assembly_resolution_id=assembly.id),
            m.Agreement(building_id=None, type=m.AgreementType.PRIVACY_NOTICE_VERSION, version="1.0"),
            m.Agreement(building_id=None, type=m.AgreementType.VENDOR_TERMS, version="1.0"),
        ])

        # ---- vendors -------------------------------------------------------------
        vendors: dict[m.Trade, m.Vendor] = {}
        for index, (name, trade, _on_call, night) in enumerate(VENDORS):
            vendor = m.Vendor(
                name=name, trade=trade, phone_e164=f"+9725012347{index + 10:02d}",
                license_number=f"L-{4100 + index}" if trade in (m.Trade.ELEVATOR, m.Trade.ELECTRIC, m.Trade.PLUMBING) else None,
                license_expiry=today + timedelta(days=300) if trade in (m.Trade.ELEVATOR, m.Trade.ELECTRIC, m.Trade.PLUMBING) else None,
                insurance_expiry=today + timedelta(days=200 + 20 * index),
                price_list_json={"visit": 25_000, "hour": 18_000}, night_callout_agorot=night, rating=4.5, active=True,
                available_shabbat_holidays=trade in (m.Trade.ELEVATOR, m.Trade.PLUMBING))
            vendors[trade] = vendor
        db.add_all(vendors.values())
        db.flush()
        contracts = {m.Trade.CLEANING: 180_000, m.Trade.GARDENING: 60_000, m.Trade.ELEVATOR: 45_000}
        for trade, vendor in vendors.items():
            on_call = trade in (m.Trade.ELEVATOR, m.Trade.PLUMBING, m.Trade.ELECTRIC, m.Trade.LOCKSMITH)
            db.add(m.BuildingVendor(building_id=building.id, vendor_id=vendor.id, trade=trade, is_default=True,
                                    is_on_call=on_call, on_call_priority=1 if on_call else None,
                                    contract_monthly_agorot=contracts.get(trade),
                                    contract_end_date=today + timedelta(days=240) if trade in contracts else None))
        db.add_all([
            m.RecurringTask(building_id=building.id, title="ניקיון חדר מדרגות ולובי", trade=m.Trade.CLEANING,
                            vendor_id=vendors[m.Trade.CLEANING].id, rrule="FREQ=WEEKLY;BYDAY=SU,WE", next_due=today + timedelta(days=2)),
            m.RecurringTask(building_id=building.id, title="גינון", trade=m.Trade.GARDENING,
                            vendor_id=vendors[m.Trade.GARDENING].id, rrule="FREQ=WEEKLY;INTERVAL=2;BYDAY=TU", next_due=today + timedelta(days=5)),
            m.RecurringTask(building_id=building.id, title="בדיקה תקופתית למעלית", trade=m.Trade.ELEVATOR,
                            vendor_id=vendors[m.Trade.ELEVATOR].id, rrule="FREQ=MONTHLY;INTERVAL=6", next_due=today + timedelta(days=60)),
        ])

        # ---- three months of charges, payments, receipts ---------------------------
        unpaid = {7: {1, 2}, 20: {2}}       # unit number -> indexes of periods left unpaid
        partial = {15: 2}                   # unit 15 paid half of the last month
        receipt_no = 0
        bank_lines: list[tuple[date, int, str, str | None, m.Payment | None, m.Expense | None]] = []
        fees_by_period: dict[int, int] = {0: 0, 1: 0, 2: 0}
        for p_index, first in enumerate(periods):
            period = f"{first.year:04d}-{first.month:02d}"
            for unit in units:
                number = int(unit.number)
                charge = m.Charge(building_id=building.id, unit_id=unit.id, period=period, type=m.ChargeType.MONTHLY,
                                  amount_agorot=MONTHLY_FEE, due_date=first + timedelta(days=9),
                                  description=f"תשלום חודשי {period}")
                db.add(charge)
                db.flush()
                if p_index in unpaid.get(number, set()):
                    continue
                amount = MONTHLY_FEE // 2 if partial.get(number) == p_index else MONTHLY_FEE
                method = [m.PaymentMethod.CARD, m.PaymentMethod.BIT, m.PaymentMethod.BANK_TRANSFER][number % 3]
                pay_day = first + timedelta(days=rng.randint(0, 8))
                fee = 0
                if method == m.PaymentMethod.CARD:
                    fee = round(amount * 0.014) + 120
                elif method == m.PaymentMethod.BIT:
                    fee = round(amount * 0.017) + 120
                fees_by_period[p_index] += fee
                payment = m.Payment(
                    building_id=building.id, unit_id=unit.id, payer_person_id=payer_of[unit.id].id,
                    amount_agorot=amount, fee_agorot=fee, method=method, received_at=at(pay_day, 12),
                    provider_payment_id=None if method == m.PaymentMethod.BANK_TRANSFER else f"seed_{period}_{number}",
                    source=m.PaymentSource.BANK_MATCH if method == m.PaymentMethod.BANK_TRANSFER else m.PaymentSource.WEBHOOK)
                db.add(payment)
                db.flush()
                db.add(m.PaymentAllocation(payment_id=payment.id, charge_id=charge.id, amount_agorot=amount))
                charge.status = m.ChargeStatus.PAID if amount == MONTHLY_FEE else m.ChargeStatus.PARTIAL
                receipt_no += 1
                receipt = m.Receipt(building_id=building.id, number=receipt_no, payment_id=payment.id, sent_at=at(pay_day, 12))
                db.add(receipt)
                db.flush()
                payment.receipt_id = receipt.id
                if method == m.PaymentMethod.BANK_TRANSFER:
                    bank_lines.append((pay_day, amount, f"העברה מ{payer_of[unit.id].full_name} דירה {number}", f"REF{period}{number:02d}", payment, None))

            # ---- expenses of the month ---------------------------------------------
            month_expenses = [
                ("ניקיון", vendors[m.Trade.CLEANING], 180_000, 12),
                ("גינון", vendors[m.Trade.GARDENING], 60_000, 14),
                ("מעלית", vendors[m.Trade.ELEVATOR], 45_000, 15),
                ("חשמל", None, 36_000 + 1_500 * p_index, 20),
                ("עמלות סליקה", None, fees_by_period[p_index], 10),
            ]
            for category, vendor, amount, day in month_expenses:
                invoice_day = first + timedelta(days=day - 1)
                expense = m.Expense(building_id=building.id, vendor_id=vendor.id if vendor else None, category=category,
                                    amount_agorot=amount, vat_included=True, invoice_number=f"{period}-{day:02d}",
                                    invoice_date=invoice_day, status=m.ExpenseStatus.PAID,
                                    approved_by_person_id=treasurer.id, paid_at=at(invoice_day + timedelta(days=5)))
                db.add(expense)
                db.flush()
                if category != "עמלות סליקה":
                    bank_lines.append((invoice_day + timedelta(days=5), -amount,
                                       f"תשלום ל{vendor.name}" if vendor else "חברת החשמל", f"EXP{expense.id}", None, expense))
            # net clearing settlement of the month (card + Bit), credited on the 10th of the next month
            cleared = db.scalar(select(func.coalesce(func.sum(m.Payment.amount_agorot - m.Payment.fee_agorot), 0)).where(
                m.Payment.building_id == building.id, m.Payment.method.in_([m.PaymentMethod.CARD, m.PaymentMethod.BIT]),
                m.Payment.provider_payment_id.like(f"seed_{period}_%")))
            settle_day = month_start(first + timedelta(days=40), 0) + timedelta(days=9)
            if settle_day <= today:
                bank_lines.append((settle_day, cleared, f"זיכוי סליקה {period}", f"CLR{period}", None, None))

        # ---- tickets ----------------------------------------------------------------
        t1_open = at(periods[1] + timedelta(days=6), 9)
        ticket1 = m.Ticket(building_id=building.id, reporter_person_id=owners[5].id, category="plumbing",
                           urgency=m.TicketUrgency.URGENT, location="חדר מדרגות, קומה 2",
                           description="נזילה מצינור בתקרת חדר המדרגות", status=m.TicketStatus.CLOSED,
                           assigned_vendor_id=vendors[m.Trade.PLUMBING].id, estimated_agorot=60_000, approved_agorot=65_000,
                           approved_by_person_id=chair.id, opened_at=t1_open, closed_at=t1_open + timedelta(days=2))
        ticket2 = m.Ticket(building_id=building.id, reporter_person_id=tenants[1].id, category="electric",
                           urgency=m.TicketUrgency.NORMAL, location="לובי", description="מנורה שרופה בלובי",
                           status=m.TicketStatus.CLOSED, assigned_vendor_id=vendors[m.Trade.ELECTRIC].id,
                           estimated_agorot=25_000, approved_agorot=25_000, opened_at=at(periods[2] + timedelta(days=3), 18),
                           closed_at=at(periods[2] + timedelta(days=5), 13))
        ticket3 = m.Ticket(building_id=building.id, reporter_person_id=owners[12].id, category="elevator",
                           urgency=m.TicketUrgency.URGENT, location="מעלית", description="המעלית נעצרת בין הקומות ומרעישה",
                           status=m.TicketStatus.SCHEDULED, assigned_vendor_id=vendors[m.Trade.ELEVATOR].id,
                           opened_at=utcnow() - timedelta(days=1), scheduled_for=utcnow() + timedelta(days=1))
        ticket4 = m.Ticket(building_id=building.id, reporter_person_id=owners[3].id, category="cleaning",
                           urgency=m.TicketUrgency.NORMAL, location="חדר אשפה", description="חדר האשפה לא נוקה השבוע",
                           status=m.TicketStatus.NEW, opened_at=utcnow() - timedelta(hours=5))
        db.add_all([ticket1, ticket2, ticket3, ticket4])
        db.flush()
        for ticket, types in ((ticket1, ["opened", "assigned", "done_by_vendor", "verified", "closed"]),
                              (ticket2, ["opened", "assigned", "done_by_vendor", "closed"]),
                              (ticket3, ["opened", "assigned", "scheduled"]), (ticket4, ["opened"])):
            for step, type_ in enumerate(types):
                db.add(m.TicketEvent(ticket_id=ticket.id, at=ticket.opened_at + timedelta(hours=6 * step),
                                     actor="system", type=type_, data_json={}))
        db.add(m.Quote(ticket_id=ticket1.id, vendor_id=vendors[m.Trade.PLUMBING].id, amount_agorot=65_000,
                       includes_vat=True, eta_date=t1_open.date() + timedelta(days=1), warranty_text="אחריות 12 חודשים",
                       status=m.QuoteStatus.CHOSEN))
        for ticket, vendor, amount, category in ((ticket1, vendors[m.Trade.PLUMBING], 65_000, "אינסטלציה"),
                                                 (ticket2, vendors[m.Trade.ELECTRIC], 25_000, "חשמל")):
            paid_day = ticket.closed_at.date() + timedelta(days=4)
            expense = m.Expense(building_id=building.id, vendor_id=vendor.id, ticket_id=ticket.id, category=category,
                                amount_agorot=amount, vat_included=True, invoice_number=f"T{ticket.id}-01",
                                invoice_date=ticket.closed_at.date(), status=m.ExpenseStatus.PAID,
                                approved_by_person_id=chair.id, paid_at=at(paid_day))
            db.add(expense)
            db.flush()
            bank_lines.append((paid_day, -amount, f"תשלום ל{vendor.name}", f"EXP{expense.id}", None, expense))

        # ---- bank statement with a running balance ---------------------------------------
        balance = 1_250_000                     # opening balance of the building account: 12,500 NIS
        for value_date, amount, description, reference, payment, expense in sorted(bank_lines, key=lambda line: line[0]):
            if value_date > today:
                continue
            balance += amount
            db.add(m.BankTransaction(
                building_id=building.id, value_date=value_date, amount_agorot=amount, description=description,
                reference=reference, balance_after_agorot=balance, import_batch_id="seed",
                match_status=m.BankMatchStatus.AUTO if (payment or expense) else m.BankMatchStatus.UNMATCHED,
                matched_payment_id=payment.id if payment else None, matched_expense_id=expense.id if expense else None))

        # ---- one debtor in the ladder (unit 7: two unpaid months) -------------------------
        unit7 = units[6]
        case = m.DebtCase(building_id=building.id, unit_id=unit7.id, opened_at=at(periods[1] + timedelta(days=10)),
                          stage=m.DebtStage.NOTICE, stage_due_at=at(periods[1] + timedelta(days=44)),
                          total_agorot=2 * MONTHLY_FEE)
        db.add(case)
        db.flush()
        for stage, day in ((m.DebtStage.REMINDER1, 9), (m.DebtStage.REMINDER2, 19), (m.DebtStage.NOTICE, 29)):
            db.add(m.DebtAction(debt_case_id=case.id, stage=stage, at=at(periods[1] + timedelta(days=day)),
                                delivery_proof="whatsapp:delivered"))

        # ---- company invoices: first month free ---------------------------------------------
        fee = max(24 * building.fee_per_unit_agorot, building.min_fee_agorot)
        for first in periods[1:]:
            db.add(m.CompanyInvoice(building_id=building.id, period=f"{first.year:04d}-{first.month:02d}",
                                    amount_agorot=fee, vat_agorot=round(fee * 18 / 118),
                                    provider_doc_id=f"seed-{first.year}{first.month:02d}", paid_at=at(first + timedelta(days=9))))

        # ---- a conversation and a lead --------------------------------------------------------
        conversation = m.Conversation(person_id=owners[3].id, phone_e164=owners[3].phone_e164, building_id=building.id,
                                      counterpart_type=m.CounterpartType.RESIDENT, state_json={},
                                      last_inbound_at=utcnow() - timedelta(hours=5))
        db.add(conversation)
        db.flush()
        db.add_all([
            m.Message(conversation_id=conversation.id, direction=m.MessageDirection.IN, body="חדר האשפה לא נוקה השבוע",
                      provider_message_id="seed_in_1", sent_at=utcnow() - timedelta(hours=5), delivery_status="received"),
            m.Message(conversation_id=conversation.id, direction=m.MessageDirection.OUT,
                      body="תודה, פתחתי קריאה לחברת הניקיון. אעדכן כשיתואם מועד. (מענה אוטומטי)",
                      provider_message_id="seed_out_1", sent_at=utcnow() - timedelta(hours=5), delivery_status="delivered"),
            m.Lead(contact_name="רחל גבאי", phone="052-5550199", address="הרימון 8, כפר סבא", units_count=18,
                   current_manager="ועד מתנדב", current_fee_agorot=28_000, status="new", source="landing"),
        ])
        db.flush()
        return {"building_id": building.id}


def summary() -> str:
    with session_scope() as db:
        counts = {name: db.scalar(select(func.count()).select_from(model)) for name, model in (
            ("buildings", m.Building), ("units", m.Unit), ("persons", m.Person), ("vendors", m.Vendor),
            ("charges", m.Charge), ("payments", m.Payment), ("receipts", m.Receipt), ("expenses", m.Expense),
            ("bank_transactions", m.BankTransaction), ("tickets", m.Ticket), ("audit_log", m.AuditLog))}
    return ", ".join(f"{k}={v}" for k, v in counts.items())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--reset", action="store_true", help="delete ALL data in the database first")
    args = parser.parse_args()

    if args.reset:
        drop_all()
    create_all()                          # no-op after `alembic upgrade head`
    with session_scope() as db:
        exists = db.scalar(select(m.Building.id).where(m.Building.name == DEMO_NAME))
    if exists:
        print(f"Demo building already exists (id={exists}). Use --reset to rebuild. {summary()}")
        return 0
    result = seed()
    print(f"Seeded demo building '{DEMO_NAME}' (id={result['building_id']}): {summary()}")
    print(f"Logins (code arrives in var/outbox.jsonl in mock mode): admin {ADMIN_PHONE}, "
          f"committee chair {DEMO_RESIDENT_PHONE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
