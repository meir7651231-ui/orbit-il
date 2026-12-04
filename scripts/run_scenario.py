"""End-to-end scenarios on the demo building, with a simulated clock and mock providers.

    python scripts/run_scenario.py billing            # package 3: three full months of billing
    python scripts/run_scenario.py billing --workdir /some/dir --quiet
    python scripts/run_scenario.py dispatch           # package 5: tickets, vendors, quotes, emergencies

`billing` builds a fresh database (never var/app.db), seeds the demo building "הדקל 12"
as of 1 December 2026 (three months of history), and then lives through December 2026,
January and February 2027 day by day. The real scheduled jobs run at their times of plan
5.4; residents pay by card link, Bit, standing card charge and bank transfer; one unit
never pays and climbs the debt ladder; vendors are paid from payment lists; a simulated
bank produces a weekly statement that is imported and matched. At the end the script
prints the balance sheet and exits 0 only if the books balance to the agora:

    opening bank balance + income - expenses = ledger balance
    ledger balance - open items = bank balance = the bank's own running balance

`dispatch` (package 5) seeds the same demo building as of 7 December 2026 and plays ten
days: three service calls through the three spending routes (300, 1,200 and 5,000 NIS),
each ending in an expense with its invoice; a night emergency in which the first on-call
vendor does not answer and the second presses 1; an emergency nobody answers (the owner is
called at minute 15); duplicate reports; a recurring task; the SLA watch; a vendor with
expired insurance. Residents, vendors and committee members write through the real WhatsApp
inbound path, calls go through MockVoice, and the scheduled jobs run at their times. It
prints a timeline per ticket and exits 0 only when every check holds.

Nothing here touches the network. Later packages add their scenarios to SCENARIOS.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

START = date(2026, 12, 1)
END = date(2027, 2, 28)
MONTHS = ["2026-12", "2027-01", "2027-02"]

# Who pays how (unit numbers of the demo building). Unit 7 never pays.
STANDING_CHARGE = {1, 2, 3, 4, 5, 6}          # card link with "monthly standing charge" in December
CARD_LINK = {8: 3, 9: 3, 10: 4, 11: 4, 12: 5, 13: 5, 14: 6}          # unit -> day of month; even units use Bit
BANK_TRANSFER = {16: 2, 17: 3, 18: 4, 19: 5, 21: 6, 22: 7, 23: 8, 24: 8}
LATE_PAYER = 15                                # pays everything it owes by bank transfer on the 18th
SETTLES_IN_JANUARY = 20                        # owes November and December, pays it all by link on 15 January
NEVER_PAYS = 7
MONTHLY_EXPENSES = [("cleaning", "ניקיון", 180_000), ("gardening", "גינון", 60_000), ("elevator", "מעלית", 45_000)]


def _configure(workdir: Path) -> None:
    """Point the application at a private database and file area BEFORE it is imported."""
    marker = workdir / ".run_scenario"
    if workdir.exists() and any(workdir.iterdir()):
        if not marker.exists():        # never wipe a directory this script did not create
            raise SystemExit(f"{workdir} is not empty and was not created by run_scenario.py; choose another --workdir")
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    marker.write_text("created by scripts/run_scenario.py; wiped on every run\n", encoding="utf-8")
    os.environ.update({
        "APP_ENV": "development", "PROVIDER_MODE": "mock", "SCHEDULER_ENABLED": "false",
        "DATABASE_URL": f"sqlite:///{workdir / 'scenario.db'}", "VAR_DIR": str(workdir),
        "FILES_DIR": str(workdir / "files"), "BASE_URL": "http://localhost:8000",
        "WHATSAPP_APP_SECRET": "", "PAYMENTS_WEBHOOK_SECRET": "", "VOICE_WEBHOOK_SECRET": "",
    })


def nis(agorot: int) -> str:
    sign = "-" if agorot < 0 else ""
    return f"{sign}{abs(agorot) // 100:,}.{abs(agorot) % 100:02d}"


def run_billing(workdir: Path, quiet: bool = False) -> int:
    _configure(workdir)

    import logging

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import func, select

    import app.main  # noqa: F401  (loads app.billing.jobs: hooks and job bodies)
    from app.adapters import factory
    from app.billing import (
        bank_import,
        charges,
        common,
        debt,
        expenses,
        ledger,
        payments,
        receipts,
        recurring,
        service,
    )
    from app.core import audit, scheduler, timeutil, webhooks
    from app.core import db as core_db
    from app.core import models as m
    from app.core.config import reset_settings_cache
    from scripts import seed_demo

    logging.getLogger("weasyprint").setLevel(logging.ERROR)
    logging.getLogger("fontTools").setLevel(logging.ERROR)
    reset_settings_cache()
    core_db.reset_engine()

    def say(text: str = "") -> None:
        if not quiet:
            print(text)

    clock = {"now": datetime.combine(START, time(7, 0))}
    timeutil.set_clock(lambda: timeutil.ensure_utc(clock["now"].replace(tzinfo=timeutil.local_tz())))

    def at(day: date, hour: int, minute: int = 0) -> datetime:
        clock["now"] = datetime.combine(day, time(hour, minute))
        return timeutil.utcnow()

    def job(name: str, now: datetime) -> None:
        scheduler.run_scheduled(name, now)

    # ---- database (through the migrations) and the demo building ------------------------
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "app" / "core" / "migrations"))
    config.attributes["configure_logging"] = False
    command.upgrade(config, "head")
    building_id = seed_demo.seed()["building_id"]
    say(f"Demo building seeded as of {START:%d.%m.%Y} (history: September-November 2026).")

    with core_db.session_scope(immediate=True) as db, audit.actor("scenario"):
        units = {int(u.number): u.id for u in charges.building_units(db, building_id)}
        vendors = {v.trade.value: v.id for v in db.scalars(select(m.Vendor))}
        chair = common.committee_people(db, building_id, approvers=True)[0].id
        treasurer = common.committee_people(db, building_id, signatories=True)[-1].id
        # The seed holds no December charges (it writes history only): catch up, as the
        # job of 25 November would have done.
        created = charges.create_monthly_charges(db, building_id, "2026-12")
        say(f"Catch-up: {len(created)} charges created for December 2026.")
        last = db.scalars(select(m.BankTransaction).where(m.BankTransaction.building_id == building_id)
                          .order_by(m.BankTransaction.value_date.desc(), m.BankTransaction.id.desc())).first()
        bank = {"balance": last.balance_after_agorot, "pending": [], "reference": 880000}

    def bank_line(day: date, description: str, amount: int) -> None:
        bank["reference"] += 1
        bank["pending"].append((day, description, str(bank["reference"]), amount))

    def pay_by_link(unit_no: int, *, method: str = "card", standing: bool = False) -> None:
        """What the resident does: asks for a payment link (as the WhatsApp agent will) and pays."""
        with core_db.session_scope(immediate=True) as db:
            link = service.get_payment_link(db, units[unit_no])
            if link["nothing_to_pay"]:
                return
            payload = factory.get_payments().build_webhook_payload(link["link_id"], method=method, recurring=standing)
            webhooks.process_payment_payload(db, payload)

    def transfer(unit_no: int, day: date, *, vague: bool = False) -> None:
        """A bank transfer for everything the unit owes; it shows up in the next statement."""
        with core_db.session_scope() as db:
            owed = payments.unit_balance(db, units[unit_no])
            name = common.payers_of(db, units[unit_no])[0].full_name
        if owed > 0:
            bank_line(day, "העברה בנקאית" if vague else f"העברה מ{name} דירה {unit_no}", owed)

    def import_statement(day: date, *, closing: bool = False) -> None:
        """The committee uploads the statement (CSV, credit/debit columns): the new lines
        of the week. closing=True is the upload of the 2nd of the month, before the month
        is closed; with no new lines it is last week's file again (nothing is added twice)."""
        if bank["pending"]:
            rows = ["תאריך,תיאור הפעולה,אסמכתא,חובה,זכות,יתרה בש\"ח"]
            for value_date, description, reference, amount in sorted(bank["pending"], key=lambda r: r[0]):
                bank["balance"] += amount
                debit, credit = (nis(-amount), "") if amount < 0 else ("", nis(amount))
                rows.append(f"{value_date:%d/%m/%Y},{description},{reference},\"{debit}\",\"{credit}\",\"{nis(bank['balance'])}\"")
            bank["pending"] = []
            bank["last_file"] = ("\n".join(rows) + "\n").encode("utf-8")
        elif not closing or "last_file" not in bank:
            return
        with core_db.session_scope(immediate=True) as db, audit.actor(f"person:{treasurer}"):
            result = bank_import.import_statement(db, building_id, bank["last_file"], f"statement-{day:%Y%m%d}.csv")
            if not result.ok:
                raise RuntimeError(f"bank import failed: {result.errors}")
            say(f"  {day:%d.%m} bank statement: {result.inserted} new lines, {len(result.match.matched)} matched, "
                f"{len(result.match.unmatched)} left for manual identification")

    def close_previous_month(day: date) -> None:
        """What the monthly close of the 3rd checks (plan 4.7 step 1); the report itself is package 6."""
        previous = common.shift_period(f"{day.year:04d}-{day.month:02d}", -1)
        with core_db.session_scope() as db:
            check = ledger.month_close_check(db, building_id, previous)
        say(f"  {day:%d.%m} closing {previous}: all bank lines matched: {'yes' if not check['unmatched_transaction_ids'] else 'no'}, "
            f"statement complete: {'yes' if check['statement_complete'] else 'no'}, "
            f"month can be closed: {'yes' if check['ok'] else 'NO'}")
        closes.append(check["ok"])

    closes: list[bool] = []

    # ---- the three months, day by day -----------------------------------------------------
    problems: list[str] = []
    day = START
    while day <= END:
        period = f"{day.year:04d}-{day.month:02d}"
        first_month = period == MONTHS[0]
        if day.day == 25:
            job("create_monthly_charges", at(day, 8, 0))
        if day.day == 1:
            say(f"\n=== {period} ===")
            job("company_invoices", at(day, 8, 30))
            job("charge_recurring", at(day, 9, 0))
            job("send_payment_requests", at(day, 10, 0))
            bank_line(day, "דמי ניהול חשבון", -1_850)
        job("retry_failed_charges", at(day, 9, 30))
        job("debt_ladder", at(day, 10, 0))
        if day.day == 10:
            job("collection_status_to_committee", at(day, 9, 0))
        at(day, 11, 0)

        # the committee approves a prepared warning letter the day after it was prepared
        with core_db.session_scope(immediate=True) as db:
            for case in debt.open_cases(db, building_id):
                letter = debt.last_action(db, case.id, m.DebtStage.WARNING_LETTER)
                if (letter is not None and letter.approved_by_person_id is None
                        and timeutil.to_local(letter.at).date() < day):
                    debt.approve_warning_letter(db, letter.id, chair)
                    say(f"  {day:%d.%m} the committee approved the warning letter of unit "
                        f"{db.get(m.Unit, case.unit_id).number}")

        # residents
        if first_month and day.day == 2:
            for unit_no in sorted(STANDING_CHARGE):
                pay_by_link(unit_no, standing=True)
        for unit_no, pay_day in CARD_LINK.items():
            if day.day == pay_day:
                pay_by_link(unit_no, method="bit" if unit_no % 2 == 0 else "card")
        for unit_no, pay_day in BANK_TRANSFER.items():
            if day.day == pay_day:
                transfer(unit_no, day)
        if day.day == 18:
            transfer(LATE_PAYER, day, vague=period == "2027-01")       # in January the transfer names nobody
        if day == date(2027, 1, 15):
            pay_by_link(SETTLES_IN_JANUARY)
        if period == "2027-02" and day.day == 4:
            transfer(SETTLES_IN_JANUARY, day)

        # vendors: invoices on the 5th, approved by the treasurer, payment list on the 8th, paid on the 9th
        if day.day == 5:
            with core_db.session_scope(immediate=True) as db, audit.actor(f"person:{treasurer}"):
                for trade, category, amount in MONTHLY_EXPENSES:
                    expense = expenses.record_expense(db, building_id, category=category, amount_agorot=amount,
                                                      vendor_id=vendors[trade], invoice_number=f"{trade[:3].upper()}-{period}",
                                                      invoice_date=day)
                    expenses.approve_expense(db, expense.id, treasurer)
                electricity = expenses.record_expense(db, building_id, category="חשמל", amount_agorot=37_500 + 700 * day.month,
                                                      invoice_number=f"IEC-{period}", invoice_date=day)
                expenses.approve_expense(db, electricity.id, treasurer)
        if day.day == 8:
            with core_db.session_scope(immediate=True) as db:
                expenses.create_payment_batch(db, building_id)
        if day.day == 9:
            with core_db.session_scope(immediate=True) as db, audit.actor(f"person:{treasurer}"):
                for batch in db.scalars(select(m.PaymentBatch).where(
                        m.PaymentBatch.building_id == building_id,
                        m.PaymentBatch.status == m.PaymentBatchStatus.SENT_TO_COMMITTEE)):
                    for item in batch.items_json:
                        bank_line(day, f"העברה ל{item['vendor'] or item['category']}", -item["amount_agorot"])
                    expenses.mark_batch_executed(db, batch.id, treasurer)
        # the clearing company pays out last month's card and Bit payments, net of its fees
        if day.day == 10:
            previous = common.shift_period(period, -1)
            with core_db.session_scope() as db:
                net = sum(p.amount_agorot - p.fee_agorot for p in db.scalars(select(m.Payment).where(
                    m.Payment.building_id == building_id, m.Payment.source == m.PaymentSource.WEBHOOK,
                    m.Payment.method.in_([m.PaymentMethod.CARD, m.PaymentMethod.BIT])))
                    if timeutil.to_local(p.received_at).strftime("%Y-%m") == previous)
            if net:
                bank_line(day, f"זיכוי סליקה משולם {previous}", net)

        # the committee uploads the bank statement once a week and at the end of the month
        last_day_of_month = (day + timedelta(days=1)).day == 1
        if day.weekday() == 6 or last_day_of_month or day.day == 2:
            import_statement(day, closing=day.day == 2)
        if day.day == 3 and day > START:
            close_previous_month(day)
        # the unidentified January transfer is identified by hand a week later
        if day == date(2027, 1, 27):
            with core_db.session_scope(immediate=True) as db, audit.actor(f"person:{treasurer}"):
                for tx in bank_import.unmatched_queue(db, building_id):
                    if tx.amount_agorot > 0:
                        bank_import.match_to_unit(db, building_id, tx.id, units[LATE_PAYER])
                        say(f"  {day:%d.%m} the committee identified a transfer of {nis(tx.amount_agorot)} NIS as unit {LATE_PAYER}")
        job("outbox_dispatch", at(day, 12, 0))

        if last_day_of_month:
            with core_db.session_scope() as db:
                status = ledger.collection_status(db, building_id, period)
                totals = ledger.ledger_totals(db, building_id, common.period_start(period), day)
                rec = ledger.reconcile(db, building_id, day)
            say(f"  end of month: collected {nis(status.collected_agorot)} of {nis(status.charged_agorot)} NIS "
                f"({status.rate_text}); overdue debt in the building {nis(status.total_debt_agorot)} NIS in {status.units_in_debt} units")
            say(f"  income {nis(totals.income_agorot)}  expenses {nis(totals.expenses_agorot)}  "
                f"ledger balance {nis(rec.ledger_balance_agorot)}  bank balance {nis(rec.bank_balance_agorot)}  "
                f"unexplained {nis(rec.difference_agorot)}")
            if not rec.balanced:
                problems.append(f"{period}: books and bank differ by {nis(rec.difference_agorot)} NIS at the end of the month")
        day += timedelta(days=1)

    # the February close happens in March: the committee uploads the statement on the 2nd
    at(END + timedelta(days=2), 11, 0)
    import_statement(END + timedelta(days=2), closing=True)
    at(END + timedelta(days=3), 8, 0)
    close_previous_month(END + timedelta(days=3))
    if not all(closes) or len(closes) < 3:
        problems.append("a month could not be closed")

    # ---- the balance sheet ---------------------------------------------------------------------
    at(END, 23, 0)
    with core_db.session_scope() as db:
        rec = ledger.reconcile(db, building_id, END)
        totals = ledger.ledger_totals(db, building_id, START, END)
        history = ledger.ledger_totals(db, building_id, None, START - timedelta(days=1))
        for payment in db.scalars(select(m.Payment).where(m.Payment.building_id == building_id)):
            if payments.allocated_total(db, payment.id) != payment.amount_agorot:
                # rows written directly by the seed have one allocation each and also satisfy this
                problems.append(f"payment {payment.id}: allocations differ from the amount")
        gaps = receipts.numbering_gaps(db, building_id)
        if gaps:
            problems.append(f"receipt numbers missing: {gaps}")
        without_receipt = db.scalar(select(func.count()).select_from(m.Payment).where(
            m.Payment.building_id == building_id, m.Payment.amount_agorot > 0, m.Payment.receipt_id.is_(None)))
        if without_receipt:
            problems.append(f"{without_receipt} payments without a receipt")
        unit_sum = sum(balance for _unit, balance in ledger.unit_balances(db, building_id))
        charged = db.scalar(select(func.coalesce(func.sum(m.Charge.amount_agorot), 0)).where(
            m.Charge.building_id == building_id, m.Charge.status != m.ChargeStatus.CANCELLED))
        paid = db.scalar(select(func.coalesce(func.sum(m.Payment.amount_agorot), 0)).where(m.Payment.building_id == building_id))
        if unit_sum != charged - paid:
            problems.append("unit balances do not add up to charges minus payments")
        counts = {name: db.scalar(select(func.count()).select_from(model).where(model.building_id == building_id))
                  for name, model in (("charges", m.Charge), ("payments", m.Payment), ("receipts", m.Receipt),
                                      ("expenses", m.Expense), ("bank lines", m.BankTransaction))}
        mandates = db.scalar(select(func.count()).select_from(m.RecurringMandate).where(
            m.RecurringMandate.status == m.MandateStatus.ACTIVE))
        cases = [(db.get(m.Unit, c.unit_id).number, c.stage.value, c.total_agorot, c.closed_reason)
                 for c in db.scalars(select(m.DebtCase).where(m.DebtCase.building_id == building_id).order_by(m.DebtCase.id))]
        actions = [(db.get(m.Unit, db.get(m.DebtCase, a.debt_case_id).unit_id).number, a.stage.value,
                    timeutil.to_local(a.at).date()) for a in db.scalars(select(m.DebtAction).order_by(m.DebtAction.at, m.DebtAction.id))
                   if timeutil.to_local(a.at).date() >= START]
        invoices = [(i.period, i.amount_agorot, i.vat_agorot) for i in db.scalars(select(m.CompanyInvoice).where(
            m.CompanyInvoice.building_id == building_id, m.CompanyInvoice.period.in_(MONTHS)).order_by(m.CompanyInvoice.period))]
        unmatched = len(bank_import.unmatched_queue(db, building_id))
        outbox = db.scalar(select(func.count()).select_from(m.Outbox))
        recurring_ok = all(recurring.active_mandate(db, units[n]) is not None for n in STANDING_CHARGE)

    if not rec.balanced:
        problems.append(f"books and bank differ by {nis(rec.difference_agorot)} NIS (statement gap {rec.statement_gap_agorot})")
    if rec.ledger_balance_agorot - rec.explained_agorot != rec.bank_balance_agorot:
        problems.append("ledger balance minus open items is not the bank balance")
    if rec.opening_agorot + rec.income_agorot - rec.expenses_agorot != rec.ledger_balance_agorot:
        problems.append("opening + income - expenses is not the ledger balance")
    if history.income_agorot + totals.income_agorot != rec.income_agorot:
        problems.append("income of the periods does not add up")
    if not recurring_ok:
        problems.append("a standing charge is missing")

    say("\nDebt cases (unit, stage, overdue NIS, closed):")
    for number, stage, total, reason in cases:
        say(f"  unit {number:>2}: {stage:<15} {nis(total):>10}  {reason or ''}")
    say("Debt ladder actions during the three months:")
    for number, stage, when in actions:
        say(f"  {when:%d.%m.%Y}  unit {number:>2}  {stage}")
    say("Management-fee invoices (period, total incl. VAT, VAT): "
        + ", ".join(f"{p} {nis(a)} ({nis(v)})" for p, a, v in invoices))
    say("Rows: " + ", ".join(f"{k} {v}" for k, v in counts.items())
        + f", active standing charges {mandates}, outgoing messages {outbox}, unmatched bank lines {unmatched}")

    print(f"\nBALANCE SHEET, building {building_id} (הדקל 12), {START:%d.%m.%Y} - {END:%d.%m.%Y}   [NIS]")
    print(f"  Bank balance before the first bank line              {nis(rec.opening_agorot):>14}")
    print(f"  + income, history before {START:%d.%m.%Y}                   {nis(history.income_agorot):>14}")
    print(f"  - expenses, history                                  {nis(history.expenses_agorot):>14}")
    print(f"  + income in the three months                         {nis(totals.income_agorot):>14}")
    for key, amount in sorted(totals.income_by_type.items()):
        print(f"        {key:<46} {nis(amount):>14}")
    print(f"  - expenses in the three months                       {nis(totals.expenses_agorot):>14}")
    for key, amount in sorted(totals.expenses_by_category.items()):
        print(f"        {key:<46} {nis(amount):>14}")
    print(f"  = LEDGER BALANCE (opening + income - expenses)       {nis(rec.ledger_balance_agorot):>14}")
    print(f"  - card/Bit payments not paid out yet (net of fees)   {nis(rec.in_transit_agorot):>14}")
    print(f"  - reported payments not yet in the bank              {nis(rec.undeposited_agorot):>14}")
    print(f"  + paid expenses not yet in the bank                  {nis(rec.expenses_not_in_bank_agorot):>14}")
    print(f"  + bank lines not identified ({rec.unmatched_bank_lines})                      {nis(rec.unmatched_bank_agorot):>14}")
    print(f"  = COMPUTED BANK BALANCE                              {nis(rec.ledger_balance_agorot - rec.explained_agorot):>14}")
    print(f"    bank balance from the imported lines               {nis(rec.bank_balance_agorot):>14}")
    print(f"    the bank's own running balance on its last line    {nis(rec.statement_balance_agorot or 0):>14}")
    print(f"    UNEXPLAINED DIFFERENCE                             {nis(rec.difference_agorot):>14}")
    if problems:
        print("\nNOT BALANCED / המאזן אינו מאוזן:")
        for problem in problems:
            print("  -", problem)
        return 1
    print("\nBALANCED / המאזן מאוזן: יתרת פתיחה + הכנסות - הוצאות = יתרת הבנק המחושבת, עד האגורה.")
    print(f"(database and generated files: {workdir})")
    return 0


# ----------------------------------------------------------------------------------------
# Package 5: vendors, service tickets and emergencies
# ----------------------------------------------------------------------------------------
DISPATCH_START = datetime(2026, 12, 7, 8, 30)        # a Monday morning
SCENARIO_VENDORS = [("שרברב השרון", "+972501234780", True, 2, 4.2), ("צנרת פלוס", "+972501234781", False, None, 3.6)]
PLUMBER_ITEMS = {"החלפת ברז": 5_000, "החלפת צינור": 95_000, "החלפת קו ראשי": 475_000}     # + visit fee 250 NIS


def run_dispatch(workdir: Path, quiet: bool = False) -> int:
    """Every flow of package 5 on the demo building, ten simulated days: the three spending
    routes end to end, a night emergency with one silent on-call vendor, an emergency that
    nobody answers, duplicate reports, a recurring task, the SLA watch and an expired
    insurance. Prints a timeline and exits 0 only when every check holds."""
    _configure(workdir)

    import logging

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import select

    import app.main  # noqa: F401  (loads app.dispatch.jobs: handlers and job bodies)
    from app.adapters import factory
    from app.core import audit, messaging, scheduler, timeutil, webhooks
    from app.core import db as core_db
    from app.core import models as m
    from app.core.config import reset_settings_cache
    from app.dispatch import emergency, quotes, recurring, sla, tickets, triage, vendor_quality
    from scripts import seed_demo

    logging.getLogger("weasyprint").setLevel(logging.ERROR)
    logging.getLogger("fontTools").setLevel(logging.ERROR)
    reset_settings_cache()
    core_db.reset_engine()
    factory.reset()
    S = m.TicketStatus
    problems: list[str] = []
    clock = {"now": DISPATCH_START}
    timeutil.set_clock(lambda: timeutil.ensure_utc(clock["now"].replace(tzinfo=timeutil.local_tz())))
    counter = {"message": 0, "outbox": 0}

    def stamp() -> str:
        return f"{timeutil.HEBREW_WEEKDAYS[clock['now'].weekday()]} {clock['now']:%d.%m %H:%M}"

    def say(text: str = "") -> None:
        if not quiet:
            print(text)

    def check(condition: bool, text: str) -> None:
        say(f"      [{'ok' if condition else 'FAILED'}] {text}")
        if not condition:
            problems.append(text)

    def first_line(text: str) -> str:
        """The first line that says something (not the greeting, not the identification line)."""
        lines = [line.strip() for line in text.splitlines() if line.strip() and "העוזר האוטומטי" not in line]
        telling = [line for line in lines if not (line.startswith("שלום ") and line.endswith(","))]
        return ((telling or lines or [""])[0])[:150]

    # ---- database, demo building, two more plumbers ------------------------------------------
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "app" / "core" / "migrations"))
    config.attributes["configure_logging"] = False
    command.upgrade(config, "head")
    building_id = seed_demo.seed()["building_id"]
    with core_db.session_scope() as db, audit.actor("scenario"):
        vendors = {v.trade.value: v for v in db.scalars(select(m.Vendor))}
        plumber = vendors["plumbing"]
        plumber.price_list_json = {**plumber.price_list_json, "items": PLUMBER_ITEMS}
        for link in db.scalars(select(m.BuildingVendor).where(m.BuildingVendor.vendor_id == plumber.id)):
            link.on_call_priority = 1
        for name, phone, linked, priority, rating in SCENARIO_VENDORS:
            extra = m.Vendor(name=name, trade=m.Trade.PLUMBING, phone_e164=phone, rating=rating, active=True,
                             night_callout_agorot=42_000, available_shabbat_holidays=True,
                             insurance_expiry=date(2027, 9, 1), license_expiry=date(2027, 9, 1))
            db.add(extra)
            db.flush()
            if linked:
                db.add(m.BuildingVendor(building_id=building_id, vendor_id=extra.id, trade=m.Trade.PLUMBING,
                                        is_default=False, is_on_call=True, on_call_priority=priority))
        db.flush()
        phones = {"plumber": plumber.phone_e164, "plumber2": SCENARIO_VENDORS[0][1], "plumber3": SCENARIO_VENDORS[1][1],
                  "electrician": vendors["electric"].phone_e164, "cleaner": vendors["cleaning"].phone_e164,
                  "admin": seed_demo.ADMIN_PHONE, "chair": seed_demo.DEMO_RESIDENT_PHONE}
        names = {plumber.phone_e164: plumber.name, vendors["electric"].phone_e164: vendors["electric"].name,
                 vendors["cleaning"].phone_e164: vendors["cleaning"].name, seed_demo.ADMIN_PHONE: "בעל החברה",
                 SCENARIO_VENDORS[0][1]: SCENARIO_VENDORS[0][0], SCENARIO_VENDORS[1][1]: SCENARIO_VENDORS[1][0]}
        committee = db.scalars(select(m.CommitteeMember).where(m.CommitteeMember.building_id == building_id)
                               .order_by(m.CommitteeMember.id)).all()
        phones["treasurer"] = db.get(m.Person, committee[1].person_id).phone_e164
        for key, unit_number in (("r8", "8"), ("r10", "10"), ("r12", "12"), ("r15", "15"), ("r18", "18"), ("r20", "20")):
            unit = db.scalars(select(m.Unit).where(m.Unit.building_id == building_id, m.Unit.number == unit_number)).one()
            person = db.scalars(select(m.Person).join(m.UnitPerson, m.UnitPerson.person_id == m.Person.id)
                                .where(m.UnitPerson.unit_id == unit.id, m.UnitPerson.role == m.UnitRole.OWNER)).first()
            phones[key] = person.phone_e164
            names[person.phone_e164] = f"{person.full_name} (דירה {unit_number})"
        for person in db.scalars(select(m.Person)):
            names.setdefault(person.phone_e164, person.full_name)
        for vendor in db.scalars(select(m.Vendor)):
            names.setdefault(vendor.phone_e164, vendor.name)
        counter["outbox"] = db.scalar(select(m.Outbox.id).order_by(m.Outbox.id.desc()).limit(1)) or 0
        building = db.get(m.Building, building_id)
        say(f"Demo building {building.address}: instant limit {nis(building.instant_limit_agorot)} NIS, quotes limit "
            f"{nis(building.quotes_limit_agorot)} NIS, emergency limit {nis(building.emergency_limit_agorot)} NIS.")
    voice = factory.get_voice()

    # ---- helpers: messages, time, printing ---------------------------------------------------
    def show_new_messages(only_to: str | None = None) -> None:
        with core_db.session_scope() as db:
            rows = db.scalars(select(m.Outbox).where(m.Outbox.id > counter["outbox"]).order_by(m.Outbox.id)).all()
            for row in rows:
                counter["outbox"] = row.id
                payload = row.payload_json or {}
                text = payload.get("body") or (payload.get("params") or {}).get("text") or payload.get("caption") or ""
                mark = {"sent": "", "queued": " (waits for the sending window)", "suppressed": " (not sent: הסר)"}.get(
                    row.status.value, f" ({row.status.value})")
                flag = " [EMERGENCY]" if row.priority.value == "emergency" else ""
                if only_to is None or row.to_phone == only_to:
                    say(f"      -> {names.get(row.to_phone, row.to_phone)}{flag}{mark}: {first_line(text)}")

    def inbound(phone: str, text: str, media: str | None = None) -> None:
        """One WhatsApp message through the real inbound path (webhook processing -> router)."""
        counter["message"] += 1
        with core_db.session_scope(immediate=True) as db:
            webhooks.process_whatsapp_payload(db, {"messages": [{
                "from_phone": phone, "text": text, "media_path": media,
                "provider_message_id": f"scenario-{counter['message']}", "received_at": timeutil.utcnow().isoformat()}]})

    def write(who: str, text: str, media: str | None = None) -> None:
        phone = phones[who]
        say(f"  {stamp()}  {names.get(phone, who)}: {text or '[קובץ]'}" + (f"  [{media}]" if media else ""))
        inbound(phone, text, media)
        show_new_messages()

    def contract_vendors_report_done() -> None:
        """13:00 on a working day: the cleaner and the gardener report the scheduled recurring work as done."""
        today = clock["now"].date()
        if timeutil.is_rest_day(today):
            return
        with core_db.session_scope() as db:
            due = [(db.get(m.Vendor, t.assigned_vendor_id).phone_e164, t.id) for t in tickets.open_tickets(db, building_id)
                   if recurring.task_id_of(db, t) and tickets.stage(db, t) == S.SCHEDULED
                   and timeutil.to_local(t.scheduled_for).date() <= today]
        for phone, ticket_id in due:
            inbound(phone, f"קריאה {ticket_id} בוצע", f"recurring-{ticket_id}.jpg")

    def job(name: str) -> None:
        scheduler.run_scheduled(name, timeutil.utcnow())

    def minute_jobs() -> None:
        job("emergency_escalation_watch")
        job("outbox_dispatch")

    def go(target: datetime, *, quiet_jobs: bool = False) -> None:
        """Move the clock to `target`, running the scheduled jobs on the way (hourly ones on
        the hour, the morning ones at 07:00 and 07:30, the every-minute ones every hour)."""
        cursor = clock["now"].replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        while cursor <= target:
            clock["now"] = cursor
            if cursor.hour == 7:
                job("recurring_tasks_open")
                clock["now"] = cursor.replace(minute=30)
                job("vendor_day_reminders")
                clock["now"] = cursor
            job("ticket_sla_watch")
            job("quote_followups")
            if cursor.hour == 13:
                contract_vendors_report_done()
            minute_jobs()
            cursor += timedelta(hours=1)
        clock["now"] = target
        minute_jobs()
        if not quiet_jobs:
            show_new_messages()
        else:
            with core_db.session_scope() as db:
                counter["outbox"] = db.scalar(select(m.Outbox.id).order_by(m.Outbox.id.desc()).limit(1)) or 0

    def newest_ticket() -> int:
        with core_db.session_scope() as db:
            return db.scalar(select(m.Ticket.id).order_by(m.Ticket.id.desc()).limit(1))

    def snapshot(ticket_id: int) -> dict:
        with core_db.session_scope() as db:
            ticket = db.get(m.Ticket, ticket_id)
            expense = db.scalars(select(m.Expense).where(m.Expense.ticket_id == ticket_id)).first()
            return {"status": ticket.status, "stage": tickets.stage(db, ticket), "vendor_id": ticket.assigned_vendor_id,
                    "estimated": ticket.estimated_agorot, "approved": ticket.approved_agorot,
                    "approved_by": ticket.approved_by_person_id, "parent": ticket.parent_ticket_id,
                    "reporters": len(tickets.reporter_ids(db, ticket)),
                    "route": (tickets.last_event(db, ticket_id, "triage").data_json["route"]
                              if tickets.has_event(db, ticket_id, "triage") else None),
                    "expense": None if expense is None else {
                        "id": expense.id, "amount": expense.amount_agorot, "file": expense.invoice_file_path,
                        "status": expense.status.value},
                    "quotes": [(q.status.value, quotes.gross_agorot(q)) for q in quotes.of_ticket(db, ticket_id)]}

    def timeline(ticket_id: int) -> None:
        skip = {"vendor_contact", "triaged", "notice_pending", "comparison_pdf", "vendor_rated"}
        with core_db.session_scope() as db:
            say(f"    timeline of ticket {ticket_id}:")
            for event in tickets.timeline(db, ticket_id):
                if event["type"] in skip:
                    continue
                data = {k: v for k, v in event["data"].items() if k in (
                    "route", "estimate_agorot", "basis", "vendor_id", "approved_agorot", "gross_agorot", "from", "reason",
                    "minute", "target", "how", "expense_id", "amount_agorot", "when_text", "merged_ticket_id", "minutes",
                    "next_due", "channel") and v is not None}
                say(f"      {timeutil.to_local(event['at']):%d.%m %H:%M}  {event['type']:<22} {event['actor']:<10} {data}")

    def dispatch_rows(ticket_id: int) -> list[tuple]:
        with core_db.session_scope() as db:
            state = emergency.state(db, ticket_id)
            rows = []
            say(f"    emergency_dispatches of ticket {ticket_id}:")
            for row in state["dispatches"]:
                vendor = db.get(m.Vendor, row["vendor_id"]) if row["vendor_id"] else None
                who = vendor.name if vendor else row["escalated_to"]
                rows.append((row["minute"], who, row["channel"], row["result"]))
                say(f"      minute {row['minute']:>2}  attempt {row['attempt_no']}  {row['channel']:<8} {who:<28} {row['result']}")
            return rows

    def finish(ticket_id: int, vendor: str, reporter: str | None, when: str, done_at: datetime, invoice: str) -> None:
        write(vendor, when)
        go(done_at)
        write(vendor, "בוצע", f"done-{ticket_id}.jpg")
        write(vendor, invoice, f"invoice-{ticket_id}.pdf")
        if reporter:
            write(reporter, "כן")

    # ===== 1. regular call, estimate about 300 NIS: assigned at once ===========================
    say("\n=== 1. Regular service call, estimate 300 NIS: assigned at once, end to end ===")
    go(datetime(2026, 12, 7, 9, 0))
    write("r8", "הברז בחדר האשפה נוזל, צריך החלפת ברז", "tap.jpg")
    t1 = newest_ticket()
    state = snapshot(t1)
    check(state["route"] == "instant" and state["estimated"] == 30_000 and state["status"] == S.ASSIGNED,
          "estimate 300 NIS is under the instant limit: the default plumber is assigned, no approval")
    finish(t1, "plumber", "r8", "אגיע מחר ב-10", datetime(2026, 12, 8, 11, 0), "חשבונית 2101 על סך 280 שקל")
    state = snapshot(t1)
    check(state["status"] == S.CLOSED and state["expense"] and state["expense"]["amount"] == 28_000
          and state["expense"]["file"] == f"invoice-{t1}.pdf", "closed, with an expense of 280 NIS that carries the invoice file")
    write("treasurer", f"אשר הוצאה {state['expense']['id']}")
    check(snapshot(t1)["expense"]["status"] == "approved", "the committee approved the expense (nobody had approved in advance)")
    timeline(t1)

    # ===== 2. estimate 1,200 NIS: one quote + approval ============================================
    say("\n=== 2. Estimate 1,200 NIS: one quote, then a committee member's approval ===")
    go(datetime(2026, 12, 8, 12, 0))
    write("r12", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    t2 = newest_ticket()
    check(snapshot(t2)["route"] == "one_quote" and snapshot(t2)["status"] == S.AWAITING_QUOTES, "one quote is asked from the default plumber")
    write("plumber", "אלף מאתיים כולל, יום ה'")
    state = snapshot(t2)
    check(state["status"] == S.AWAITING_APPROVAL and state["vendor_id"] is None, "the quote waits for approval; no work order yet")
    write("chair", f"אשר קריאה {t2}")
    state = snapshot(t2)
    check(state["status"] == S.ASSIGNED and state["approved"] == 120_000 and state["approved_by"] is not None,
          "approved by a committee member: approved_by_person_id is set and the work order went out")
    write("plumber", "אגיע ביום חמישי ב-9")
    go(datetime(2026, 12, 10, 12, 0))
    write("plumber", "בוצע", f"done-{t2}.jpg")
    write("plumber", "חשבונית 2102", f"invoice-{t2}.pdf")
    say("    (the reporter does not answer: after 48 hours the ticket is verified)")
    go(datetime(2026, 12, 12, 13, 0), quiet_jobs=True)
    state = snapshot(t2)
    check(state["status"] == S.CLOSED and state["expense"] and state["expense"]["amount"] == 120_000
          and state["expense"]["status"] == "approved" and state["expense"]["file"] == f"invoice-{t2}.pdf",
          "closed after 48 hours of silence; expense of 1,200 NIS with the invoice, approved under the member's approval")
    timeline(t2)

    # ===== 3. estimate 5,000 NIS: three quotes + approval =========================================
    say("\n=== 3. Estimate 5,000 NIS: three quotes, comparison, approval ===")
    go(datetime(2026, 12, 13, 9, 0))
    write("r15", "נזילה בחניון, צריך החלפת קו ראשי")
    t3 = newest_ticket()
    check(snapshot(t3)["route"] == "three_quotes" and len(snapshot(t3)["quotes"]) == 3, "three plumbers are asked for a quote")
    write("plumber", "4800 כולל מעמ, יום ג', שנה אחריות")
    write("plumber2", "חמשת אלפים + מעמ")
    check(snapshot(t3)["status"] == S.AWAITING_QUOTES, "the committee is not asked while a quote is still missing")
    say("    (the third plumber does not answer: reminder after 24 hours, 'no response' after 48)")
    go(datetime(2026, 12, 15, 10, 0))
    state = snapshot(t3)
    check(state["status"] == S.AWAITING_APPROVAL and sorted(q[0] for q in state["quotes"]) == ["no_response", "received", "received"],
          "after 48 hours the missing quote is 'no response' and the comparison goes to the committee")
    with core_db.session_scope() as db:
        table = quotes.comparison(db, t3)
        for row in table["rows"]:
            say(f"      quote {row['quote_id']}: {row['vendor_name']:<18} {nis(row['gross_agorot']):>10} NIS incl. VAT"
                + ("   <- recommended" if row["quote_id"] == table["recommended_quote_id"] else ""))
        say(f"      {table['reason_he']}")
        check([r["gross_agorot"] for r in table["rows"]] == [480_000, 590_000] and table["fewer_than_wanted"],
              "quotes are compared including VAT (5,000 + VAT = 5,900), and the committee is told that 2 of 3 arrived")
    write("treasurer", f"אשר קריאה {t3}")
    state = snapshot(t3)
    check(state["status"] == S.ASSIGNED and state["approved"] == 480_000 and state["approved_by"] is not None,
          "approved: the cheapest plumber gets the order at 4,800 NIS")
    finish(t3, "plumber", "r15", "מחר ב-8", datetime(2026, 12, 16, 15, 0), "חשבונית 2103 על סך 4,800 ש\"ח")
    state = snapshot(t3)
    check(state["status"] == S.CLOSED and state["expense"] and state["expense"]["amount"] == 480_000
          and state["expense"]["file"] == f"invoice-{t3}.pdf", "closed, with an expense of 4,800 NIS and its invoice")
    timeline(t3)

    # ===== 4. no work order above the limit without an approver ====================================
    say("\n=== 4. A work order above the limit without approved_by_person_id is refused ===")
    with core_db.session_scope() as db:
        probe = tickets.create(db, building_id, category="plumbing", description="בדיקת תקרה", location="גג")
        tickets.transition(db, probe, S.TRIAGED)
        refused = False
        try:
            triage.assign(db, probe, db.get(m.Vendor, plumber.id), approved_agorot=120_000, basis="manual")
        except triage.ApprovalRequired:
            refused = True
        tickets.transition(db, probe, S.CANCELLED, data={"reason": "scenario probe"})
    check(refused, "1,200 NIS with no approver: ApprovalRequired, nothing was sent")

    # ===== 5. night emergency: on-call 1 silent, on-call 2 presses 1 ================================
    say("\n=== 5. Night emergency: on-call 1 does not answer, on-call 2 presses 1 ===")
    night = datetime(2026, 12, 17, 2, 0)
    go(night, quiet_jobs=True)
    voice.set_script({phones["plumber"]: {"answered": False}, phones["plumber2"]: {"answered": True, "digits": "1"}})
    write("r20", "הצפה בחניון, מים בכל מקום")
    t5 = newest_ticket()
    for minute in range(1, 12):
        clock["now"] = night + timedelta(minutes=minute)
        minute_jobs()
        with core_db.session_scope() as db:
            new = db.scalar(select(m.Outbox.id).order_by(m.Outbox.id.desc()).limit(1)) or 0
        if new > counter["outbox"]:
            say(f"  {stamp()}  (minute {minute})")
            show_new_messages()
    rows = dispatch_rows(t5)
    check([(r[0], r[2]) for r in rows] == [(0, "whatsapp"), (0, "voice"), (5, "voice"), (10, "whatsapp"), (10, "voice")],
          "emergency_dispatches rows at minutes 0, 5 and 10")
    check(rows[-1][1] == SCENARIO_VENDORS[0][0] and rows[-1][3] == "accepted" and all(r[3] == "no_answer" for r in rows[:3]),
          "on-call 1 never answered; on-call 2 accepted at minute 10")
    with core_db.session_scope() as db:
        told = [r.payload_json["params"]["text"] for r in db.scalars(select(m.Outbox).where(
            m.Outbox.to_phone == phones["r20"], m.Outbox.kind == m.OutboxKind.TEMPLATE)) if r.status == m.OutboxStatus.SENT]
    check(any(SCENARIO_VENDORS[0][0] in text and "בדרך" in text for text in told), "the resident was told, at night, that on-call 2 is on the way")
    write("plumber2", "20 דקות")
    clock["now"] = night + timedelta(minutes=35)
    write("plumber2", "הגעתי")
    clock["now"] = night + timedelta(minutes=95)
    write("plumber2", "בוצע, סגרתי את הקו והחלפתי מחבר", f"done-{t5}.jpg")
    write("plumber2", "חשבונית 778 על סך 900 שקל", f"invoice-{t5}.pdf")
    go(datetime(2026, 12, 17, 8, 5))
    with core_db.session_scope() as db:
        report = tickets.last_event(db, t5, "incident_report")
    check(report is not None, "the incident report was produced in the morning and sent to the committee")
    write("r20", "כן")
    state = snapshot(t5)
    check(state["status"] == S.CLOSED and state["expense"] and state["expense"]["amount"] == 90_000
          and state["approved_by"] is None, "closed; 900 NIS is within the emergency limit, no prior approval was needed")
    timeline(t5)

    # ===== 6. emergency that nobody answers: the owner is called at minute 15 =======================
    say("\n=== 6. Night emergency that nobody answers: the owner is called at minute 15 ===")
    night = datetime(2026, 12, 18, 1, 30)
    go(night, quiet_jobs=True)
    silent = {"answered": False}
    voice.set_script({phones[k]: silent for k in ("plumber", "plumber2", "admin", "chair")})
    calls_before = len(voice.calls)
    write("r18", "התפוצץ צינור בחדר מדרגות, המים יורדים במדרגות")
    t6 = newest_ticket()
    for minute in range(1, 17):
        clock["now"] = night + timedelta(minutes=minute)
        minute_jobs()
    show_new_messages()
    rows = dispatch_rows(t6)
    owner_calls = [call for call in voice.calls[calls_before:] if call["to"] == phones["admin"]]
    check([r[0] for r in rows] == [0, 0, 5, 10, 10, 15, 15] and len(owner_calls) == 1
          and timeutil.to_local(datetime.fromisoformat(owner_calls[0]["at"])).strftime("%H:%M") == "01:45",
          "two on-call vendors silent; the owner (and the committee chair) are called at minute 15")
    check(snapshot(t6)["status"] == S.ESCALATED, "the ticket is escalated to the owner")
    say("    (the owner reaches the second plumber by phone and assigns the ticket by hand)")
    clock["now"] = night + timedelta(minutes=25)
    with core_db.session_scope() as db:
        admin_id = db.scalar(select(m.Person.id).where(m.Person.phone_e164 == phones["admin"]))
        second = db.scalar(select(m.Vendor.id).where(m.Vendor.phone_e164 == phones["plumber2"]))
        triage.assign_manually(db, t6, second, admin_id)
    show_new_messages()
    write("plumber2", "בוצע", f"done-{t6}.jpg")
    write("plumber2", "חשבונית 779 על סך 1,100 שקל", f"invoice-{t6}.pdf")
    write("r18", "כן")
    check(snapshot(t6)["status"] == S.CLOSED and snapshot(t6)["expense"]["amount"] == 110_000, "closed after the owner stepped in")

    # ===== 7. two reports of the same fault ===========================================================
    say("\n=== 7. Two residents report the same fault within 48 hours: one ticket ===")
    go(datetime(2026, 12, 18, 9, 0), quiet_jobs=True)
    write("r8", "המנורה בלובי לא עובדת")
    t7 = newest_ticket()
    go(datetime(2026, 12, 19, 20, 30), quiet_jobs=True)          # Saturday evening, 35 hours later
    write("r10", "אין אור בלובי, המנורה שרופה", "lobby.jpg")
    duplicate = newest_ticket()
    state = snapshot(t7)
    check(snapshot(duplicate)["parent"] == t7 and snapshot(duplicate)["status"] == S.CANCELLED and state["reporters"] == 2,
          "the second report was merged into the first ticket, which now has two reporters")
    timeline(t7)

    # ===== 8. a recurring task ========================================================================
    say("\n=== 8. Recurring task: opens on its day, next_due moves after closing ===")
    go(datetime(2026, 12, 20, 14, 0), quiet_jobs=True)
    with core_db.session_scope() as db:
        task = db.scalars(select(m.RecurringTask).where(m.RecurringTask.building_id == building_id,
                                                        m.RecurringTask.trade == m.Trade.CLEANING)).one()
        say(f"    task: {task.title}, rule {task.rrule} (the cleaner has a service contract; he reports 'done' at 13:00)")
        rounds = []
        for ticket in db.scalars(select(m.Ticket).where(m.Ticket.building_id == building_id).order_by(m.Ticket.id)):
            if recurring.task_id_of(db, ticket) != task.id:
                continue
            opened = tickets.last_event(db, ticket.id, "opened")
            done = tickets.last_event(db, ticket.id, "recurring_done")
            rounds.append({"id": ticket.id, "due": opened.data_json["due"], "opened": timeutil.to_local(ticket.opened_at),
                           "status": ticket.status, "next_due": done.data_json["next_due"] if done else None,
                           "expenses": db.scalar(select(m.Expense.id).where(m.Expense.ticket_id == ticket.id).limit(1))})
        for row in rounds:
            say(f"      ticket {row['id']}: due {row['due']}, opened {row['opened']:%d.%m %H:%M}, {row['status'].value}, "
                f"next_due after closing: {row['next_due']}")
        say(f"    recurring_tasks.next_due is now {task.next_due}, last_done_ticket_id {task.last_done_ticket_id}")
        check(len(rounds) >= 3 and all(row["opened"].strftime("%Y-%m-%d %H:%M") == f"{row['due']} 07:00" for row in rounds),
              "every round opened a ticket on its due day, at 07:00")
        check(all(row["status"] == S.CLOSED and row["expenses"] is None for row in rounds),
              "every round was closed by the vendor's report, with no invoice of its own (contract work)")
        chain = [row["next_due"] for row in rounds[:-1]] == [row["due"] for row in rounds[1:]]
        expected = recurring.next_occurrence(task.rrule, date.fromisoformat(rounds[-1]["due"]))
        check(chain and task.next_due == expected and task.last_done_ticket_id == rounds[-1]["id"],
              f"next_due moved after each closing to the next date of the rule; it is now {expected}")
        first_round = rounds[0]["id"]
    timeline(first_round)

    # ===== 9. SLA =======================================================================================
    say("\n=== 9. SLA watch: 7 days (normal) and 48 hours (urgent) ===")
    with core_db.session_scope() as db:
        seeded = db.scalars(select(m.Ticket).where(m.Ticket.id <= 4).order_by(m.Ticket.id)).all()
        for ticket in seeded:
            escalated = tickets.last_event(db, ticket.id, "escalated")
            if escalated is None:
                continue
            hours = (timeutil.ensure_utc(escalated.at) - timeutil.ensure_utc(ticket.opened_at)).total_seconds() / 3600
            say(f"    seeded ticket {ticket.id} ({ticket.urgency.value}, was {escalated.data_json['from']}): "
                f"escalated {hours:.0f} hours after it was opened")
        normal = next(t for t in seeded if t.urgency == m.TicketUrgency.NORMAL and t.status == S.ESCALATED)
        urgent = next(t for t in seeded if t.urgency == m.TicketUrgency.URGENT and t.status == S.ESCALATED)
        check(sla.deadline(normal) <= timeutil.ensure_utc(tickets.last_event(db, normal.id, "escalated").at)
              and sla.deadline(urgent) <= timeutil.ensure_utc(tickets.last_event(db, urgent.id, "escalated").at),
              "the seeded normal ticket (never handled) and the seeded urgent ticket were escalated only after their targets")
        early = []
        for event in db.scalars(select(m.TicketEvent).where(m.TicketEvent.type == "escalated")):
            if (event.data_json or {}).get("reason") == "sla" and timeutil.ensure_utc(event.at) < sla.deadline(db.get(m.Ticket, event.ticket_id)):
                early.append(event.ticket_id)
        check(not early, "no ticket anywhere was escalated by the SLA watch before its target")

    # ===== 10. expired insurance =======================================================================
    say("\n=== 10. A vendor whose insurance expired is not assigned; the owner is told ===")
    with core_db.session_scope() as db:
        electrician = db.scalars(select(m.Vendor).where(m.Vendor.phone_e164 == phones["electrician"])).one()
        electrician.insurance_expiry = clock["now"].date() - timedelta(days=1)
        check(not vendor_quality.is_eligible(electrician), "the electrician's insurance expired yesterday")
    go(datetime(2026, 12, 20, 15, 0), quiet_jobs=True)
    write("r12", "התאורה בחניון לא עובדת")
    t10 = newest_ticket()
    state = snapshot(t10)
    with core_db.session_scope() as db:
        alert = db.scalars(select(m.AuditLog).where(m.AuditLog.action == "vendor_not_eligible").order_by(m.AuditLog.id.desc())).first()
    check(state["vendor_id"] is None and state["status"] == S.ESCALATED and alert is not None,
          "nobody was assigned, the ticket went to the owner, and the owner was alerted about the expired insurance")

    # ---- summary ---------------------------------------------------------------------------------------
    with core_db.session_scope() as db:
        say("\n=== Summary ===")
        stats = sla.monthly_stats(db, building_id, "2026-12")
        say(f"  December 2026: {stats['opened']} tickets opened, {stats['closed']} closed, average handling "
            f"{stats['avg_hours_to_close']:.1f} hours, {len(stats['emergencies'])} emergencies")
        for row in vendor_quality.building_vendors(db, building_id):
            if row["tickets_closed"] or row["emergency_calls"]:
                say(f"  {row['name']:<22} rating {row['rating']}  closed {row['tickets_closed']}  late {row['late']}  "
                    f"emergency calls {row['emergency_calls']} (missed {row['emergency_missed']})  invoiced {nis(row['total_invoiced_agorot'])} NIS")
        waiting = db.scalars(select(m.Outbox).where(m.Outbox.status == m.OutboxStatus.QUEUED)).all()
        emergencies_waiting = [r for r in waiting if r.priority == m.OutboxPriority.EMERGENCY]
        check(not emergencies_waiting, "no emergency message was ever left waiting for the sending window")
        failed = db.scalars(select(m.Job).where(m.Job.status == m.JobStatus.FAILED)).all()
        check(not failed, "no scheduled job failed")
        assert messaging.MAX_ATTEMPTS
    if problems:
        print("\nDISPATCH SCENARIO FAILED:")
        for problem in problems:
            print("  -", problem)
        return 1
    print(f"\nDISPATCH SCENARIO OK: all checks passed. (database and generated files: {workdir})")
    return 0


SCENARIOS = {"billing": run_billing, "dispatch": run_dispatch}


def main() -> int:
    parser = argparse.ArgumentParser(description="Run an end-to-end scenario on the demo building.")
    parser.add_argument("scenario", choices=sorted(SCENARIOS))
    parser.add_argument("--workdir", type=Path, default=None,
                        help="directory for the scenario database and files (default: var/scenario-<name>; it is wiped first)")
    parser.add_argument("--quiet", action="store_true", help="print only the balance sheet")
    args = parser.parse_args()
    workdir = (args.workdir or ROOT / "var" / f"scenario-{args.scenario}").resolve()
    return SCENARIOS[args.scenario](workdir, args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
