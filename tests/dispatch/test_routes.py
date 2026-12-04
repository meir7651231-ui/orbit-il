"""Criteria 2, 3 and 7: the three spending routes end to end (each ends with an expense that
has an invoice file), no work order above the limit without approved_by_person_id, and no
work for a vendor whose licence or insurance expired (the owner is told).

The tickets are opened by a resident in WhatsApp (the real inbound path, MockLLM), the
vendors answer in WhatsApp, a committee member approves in WhatsApp.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.billing import expenses
from app.core import files
from app.core import models as m
from app.dispatch import approvals, completion, jobs, quotes, tickets, triage
from tests.agent.conftest import PHONES
from tests.dispatch.conftest import VENDOR_PHONES

S = m.TicketStatus


def _expense(db, ticket_id: int) -> m.Expense:
    db.expire_all()
    return db.scalars(select(m.Expense).where(m.Expense.ticket_id == ticket_id)).one()


def _finish(flow, vendor: str, ticket_id: int, *, invoice_caption: str = "חשבונית 7741") -> None:
    """Schedule, do the work, send the invoice; the reporter confirms."""
    assert f"קריאה מספר {ticket_id}" in flow.say(vendor, "אגיע מחר ב-10")[0]
    assert flow.ticket(ticket_id).status == S.SCHEDULED
    assert any("נקבע ביקור" in text and "8.12.2026, בשעה 10:00" in text for text in flow.sent_to("owner2"))
    flow.advance(days=1)
    assert "חשבונית" in flow.say(vendor, "בוצע", "after.jpg")[0]
    assert flow.ticket(ticket_id).status == S.DONE_BY_VENDOR
    assert any("האם התקלה טופלה?" in text for text in flow.sent_to("owner2"))
    flow.say(vendor, invoice_caption, "invoice-7741.pdf")


# ---- criterion 2, route 1: estimate 300 NIS -> assigned at once ----------------------------------------
def test_route_instant_estimate_300(flow, db, world):
    reply = flow.say_all("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    assert any(to == PHONES["owner2"] and f"פתחתי קריאה מספר {ticket.id}" in text for to, text in reply)
    assert (ticket.status, ticket.estimated_agorot, ticket.assigned_vendor_id) == (S.ASSIGNED, 30_000, world.vendors["plumber"].id)
    assert ticket.approved_agorot == world.building.instant_limit_agorot == 50_000 and ticket.approved_by_person_id is None
    triage_event = tickets.last_event(db, ticket.id, "triage").data_json
    assert (triage_event["route"], triage_event["basis"]) == ("instant", "price_list")
    order = [text for to, text in reply if to == VENDOR_PHONES["plumber"]]
    assert len(order) == 1 and "הזמנת עבודה" in order[0] and "הדקל 12" in order[0] and "מאושר עד 500.00 ₪" in order[0]
    assert "יוסי כהן, 050-1110002" in order[0], "the contact person of the work order is the reporter"
    assert db.scalar(select(func.count()).select_from(m.Quote)) == 0
    assert not any(to in (PHONES["chair"], PHONES["treasurer"]) for to, _ in reply), "no approval is needed under the instant limit"

    _finish(flow, "plumber", ticket.id)
    assert "מה הסכום הכולל" in flow.sent_to("plumber")[-1]            # a capped order has no agreed price: the vendor is asked
    assert flow.say("plumber", "280 שקל")[0].count("280.00") == 1
    assert flow.ticket(ticket.id).status == S.DONE_BY_VENDOR and db.scalar(select(func.count()).select_from(m.Expense)) == 0
    assert "טופלה" in flow.say("owner2", "כן")[0]

    ticket = flow.ticket(ticket.id)
    expense = _expense(db, ticket.id)
    assert ticket.status == S.CLOSED and ticket.closed_at is not None
    assert (expense.amount_agorot, expense.vendor_id, expense.invoice_file_path, expense.invoice_number) == (
        28_000, world.vendors["plumber"].id, "invoice-7741.pdf", "7741")
    assert expense.category == "אינסטלציה" and expense.status == m.ExpenseStatus.PENDING_APPROVAL
    # nobody approved in advance, so a committee member approves the expense itself
    assert any(f"אשר הוצאה {expense.id}" in text for text in flow.sent_to("chair"))
    assert "אושרה" in flow.say("treasurer", f"אשר הוצאה {expense.id}")[0]
    expense = _expense(db, ticket.id)
    assert expense.status == m.ExpenseStatus.APPROVED and expense.approved_by_person_id == world.people["treasurer"].id
    assert expenses.create_payment_batch(db, world.building.id).total_agorot == 28_000     # package 3 takes it from here


# ---- criterion 2, route 2: estimate 1,200 NIS -> one quote + approval ------------------------------------
def test_route_one_quote_estimate_1200(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור", "leak.jpg")
    ticket = flow.ticket()
    assert (ticket.status, ticket.estimated_agorot, ticket.assigned_vendor_id) == (S.AWAITING_QUOTES, 120_000, None)
    assert tickets.last_event(db, ticket.id, "triage").data_json["route"] == "one_quote"
    asked = flow.sent_to("plumber")
    assert "נבקש הצעת מחיר" in asked[0] and "תמונה מהמקום" in asked[1]
    assert [q.status for q in quotes.of_ticket(db, ticket.id)] == [m.QuoteStatus.REQUESTED]

    echo = flow.say("plumber", "אלף מאתיים כולל, יום ג'")[-1]
    assert "1,200.00 ₪ כולל מע\"מ" in echo and "8.12.2026" in echo, "what was understood is echoed back to the vendor"
    quote = quotes.of_ticket(db, ticket.id)[0]
    db.refresh(quote)
    assert (quote.status, quote.amount_agorot, quote.includes_vat, quote.eta_date) == (
        m.QuoteStatus.RECEIVED, 120_000, True, date(2026, 12, 8))
    assert quote.raw_message_id is not None
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.AWAITING_APPROVAL and ticket.assigned_vendor_id is None
    assert not any("הזמנת עבודה" in text for text in flow.sent_to("plumber")), "no work order before the approval"
    for member in ("chair", "treasurer"):
        request = flow.sent_to(member)
        assert f"אשר קריאה {ticket.id}" in request[0] and "1,200.00" in request[0] and "השוואת הצעות מחיר" in request[1]
    pdf_key = tickets.last_event(db, ticket.id, "comparison_pdf").data_json["file_path"]
    assert files.get_storage().read(pdf_key).startswith(b"%PDF")

    assert "האישור נרשם" in flow.say("chair", f"אשר קריאה {ticket.id}")[0]
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.assigned_vendor_id, ticket.approved_agorot, ticket.approved_by_person_id) == (
        S.ASSIGNED, world.vendors["plumber"].id, 120_000, world.people["chair"].id)
    assert any("הזמנת עבודה" in text and "המחיר המאושר: 1,200.00 ₪" in text for text in flow.sent_to("plumber"))
    db.refresh(quote)
    assert quote.status == m.QuoteStatus.CHOSEN
    audit_row = db.scalars(select(m.AuditLog).where(m.AuditLog.action == "ticket_approved")).one()
    assert audit_row.actor == f"person:{world.people['chair'].id}" and audit_row.entity_id == ticket.id

    _finish(flow, "plumber", ticket.id)
    assert "1,200.00" in flow.sent_to("plumber")[-1], "the invoice is taken at the approved price"
    flow.say("owner2", "כן, טופל")
    ticket = flow.ticket(ticket.id)
    expense = _expense(db, ticket.id)
    assert ticket.status == S.CLOSED
    assert (expense.amount_agorot, expense.invoice_file_path, expense.status, expense.approved_by_person_id) == (
        120_000, "invoice-7741.pdf", m.ExpenseStatus.APPROVED, world.people["chair"].id), \
        "an invoice within what the member approved is approved in that member's name"


# ---- criterion 2, route 3: estimate 5,000 NIS -> three quotes + approval ---------------------------------
def test_route_three_quotes_estimate_5000(flow, db, world):
    flow.say("owner2", "נזילה בחניון, צריך החלפת קו ראשי")
    ticket = flow.ticket()
    assert (ticket.status, ticket.estimated_agorot) == (S.AWAITING_QUOTES, 500_000)
    assert tickets.last_event(db, ticket.id, "triage").data_json["route"] == "three_quotes"
    asked = {q.vendor_id for q in quotes.of_ticket(db, ticket.id)}
    assert asked == {world.vendors[k].id for k in ("plumber", "plumber2", "plumber3")}
    for vendor in ("plumber", "plumber2", "plumber3"):
        assert "נבקש הצעת מחיר" in flow.sent_to(vendor)[0]

    flow.say("plumber", "4800 כולל מעמ, יום חמישי, שנה אחריות")
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES, "two quotes are still missing"
    flow.say("plumber2", "חמשת אלפים + מעמ")
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES
    assert flow.sent_to("chair") == []
    flow.say("plumber3", "4,500 ש\"ח כולל מע\"מ, 14.12")
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.AWAITING_APPROVAL

    table = quotes.comparison(db, ticket.id)
    assert [(r["vendor_name"], r["gross_agorot"]) for r in table["rows"]] == [
        ("צנרת פלוס", 450_000), ("אינסטלציה מהירה", 480_000), ("שרברב השרון", 590_000)], "compared including VAT"
    cheapest = table["rows"][0]
    assert table["recommended_quote_id"] == cheapest["quote_id"] and "הזולה ביותר" in table["reason_he"]
    assert table["wanted"] == 3 and table["received"] == 3 and not table["fewer_than_wanted"]
    request = flow.sent_to("chair")[0]
    assert all(name in request for name in ("צנרת פלוס", "אינסטלציה מהירה", "שרברב השרון")) and "4,500.00" in request

    # the committee may choose another quote than the recommended one: "אשר הצעה <id>"
    chosen = next(r for r in table["rows"] if r["vendor_name"] == "אינסטלציה מהירה")
    assert "אינסטלציה מהירה" in flow.say("treasurer", f"אשר הצעה {chosen['quote_id']}")[0]
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.assigned_vendor_id, ticket.approved_agorot, ticket.approved_by_person_id) == (
        S.ASSIGNED, world.vendors["plumber"].id, 480_000, world.people["treasurer"].id)
    statuses = {db.get(m.Vendor, q.vendor_id).name: q.status.value for q in quotes.of_ticket(db, ticket.id)}
    assert statuses == {"אינסטלציה מהירה": "chosen", "שרברב השרון": "rejected", "צנרת פלוס": "rejected"}
    assert not any("הזמנת עבודה" in text for who in ("plumber2", "plumber3") for text in flow.sent_to(who))

    _finish(flow, "plumber", ticket.id, invoice_caption="חשבונית מס 9001 על סך 4,800 ש\"ח")
    flow.say("owner2", "כן")
    expense = _expense(db, ticket.id)
    assert flow.ticket(ticket.id).status == S.CLOSED
    assert (expense.amount_agorot, expense.invoice_file_path, expense.invoice_number, expense.status) == (
        480_000, "invoice-7741.pdf", "9001", m.ExpenseStatus.APPROVED)


def test_a_quote_within_the_instant_limit_needs_no_approval(flow, db, world):
    """Unknown cost -> one quote; the quote comes back under 500 NIS -> ordered at once."""
    ticket = jobs.open_ticket(db, world.building.id, category="locksmith", description="המנעול של דלת חדר האשפה שבור",
                              location="חדר אשפה", reporter_person_id=world.people["owner2"].id)
    db.commit()
    assert (ticket.status, ticket.estimated_agorot) == (S.AWAITING_QUOTES, None), "no basis for an estimate: ask for a price"
    flow.say("locksmith", "350 כולל מעמ")
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.approved_agorot, ticket.approved_by_person_id) == (S.ASSIGNED, 35_000, None)
    assert flow.sent_to("chair") == []


def test_one_quote_above_the_quotes_limit_asks_two_more_vendors(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "4,200 כולל מע\"מ")
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES
    assert len(quotes.of_ticket(db, ticket.id)) == 3
    assert "נבקש הצעת מחיר" in flow.sent_to("plumber2")[0] and flow.sent_to("chair") == []


# ---- criterion 3: no work order above the limit without approved_by_person_id -----------------------------
def test_no_work_order_above_the_limit_without_an_approver(flow, db, world):
    ticket = jobs.open_ticket(db, world.building.id, category="plumbing", description="החלפת צינור ראשי", location="חניון",
                              estimate_agorot=120_000)
    db.commit()
    plumber = world.vendors["plumber"]
    before = flow.last_outbox_id()
    with pytest.raises(triage.ApprovalRequired):
        triage.assign(db, ticket, plumber, approved_agorot=120_000, basis="manual")
    db.rollback()
    ticket = flow.ticket(ticket.id)
    assert ticket.assigned_vendor_id is None and ticket.status == S.AWAITING_QUOTES

    # even if some code path set the fields by hand, the work order itself refuses to leave
    ticket.assigned_vendor_id, ticket.approved_agorot, ticket.approved_by_person_id = plumber.id, 120_000, None
    with pytest.raises(triage.ApprovalRequired):
        triage.send_work_order(db, ticket)
    assert db.scalar(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == "work_order_refused")) == 1
    db.rollback()
    assert not any("הזמנת עבודה" in text for text in flow.sent_to("plumber", before))
    assert db.scalar(select(func.count()).select_from(m.TicketEvent).where(m.TicketEvent.type == "work_order_sent")) == 0

    # exactly at the limit no approver is needed; one agora above it one is
    ticket = flow.ticket(ticket.id)
    assert triage.needs_approver(db, ticket, 50_000) is False and triage.needs_approver(db, ticket, 50_001) is True
    # with a committee member's approval the same order goes out
    quote = quotes.of_ticket(db, ticket.id)[0]
    quotes.record(db, quote, amount_agorot=120_000, includes_vat=True)
    approvals.approve(db, ticket.id, world.people["chair"].id)
    db.commit()
    assert any("הזמנת עבודה" in text for text in flow.sent_to("plumber", before))
    assert flow.ticket(ticket.id).approved_by_person_id == world.people["chair"].id


def test_only_an_approver_of_the_building_may_approve_and_not_for_themselves(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    people = world.people
    # a resident, a committee member who may not approve, a member of another building: all refused
    for key in ("owner2", "member_only", "other_building"):
        with pytest.raises(approvals.ApprovalError):
            approvals.approve(db, ticket.id, people[key].id)
    assert "רק חבר נציגות" in flow.say("member_only", f"אשר קריאה {ticket.id}")[0]
    assert flow.ticket(ticket.id).status == S.AWAITING_APPROVAL
    # the resident agent has no way to approve either: the message is not a committee command for a resident
    flow.say("owner2", f"אשר קריאה {ticket.id}")
    assert flow.ticket(ticket.id).status == S.AWAITING_APPROVAL

    # a committee member who is the vendor cannot approve a payment to themselves
    world.vendors["plumber"].phone_e164 = PHONES["treasurer"]
    db.commit()
    with pytest.raises(approvals.ApprovalError, match="themselves"):
        approvals.approve(db, ticket.id, people["treasurer"].id)
    assert "אינו מאשר תשלום לעצמו" in flow.say("treasurer", f"אשר קריאה {ticket.id}")[0]
    assert flow.ticket(ticket.id).status == S.AWAITING_APPROVAL
    approvals.approve(db, ticket.id, people["chair"].id)              # another member can
    db.commit()
    assert flow.ticket(ticket.id).status == S.ASSIGNED


def test_own_unit_rule_like_package_3(flow, db, world):
    """A ticket recorded as serving one unit cannot be approved by a member who owns that unit."""
    unit1 = world.units["1"]                                           # the chair's unit
    ticket = jobs.open_ticket(db, world.building.id, category="plumbing", description="החלפת צינור משותף שעובר בדירה",
                              location="דירה 1", unit_id=unit1.id, estimate_agorot=120_000)
    quotes.record(db, quotes.of_ticket(db, ticket.id)[0], amount_agorot=120_000, includes_vat=True)
    db.commit()
    with pytest.raises(approvals.ApprovalError, match="own unit"):
        approvals.approve(db, ticket.id, world.people["chair"].id)
    assert "דירה שלו" in flow.say("chair", f"אשר קריאה {ticket.id}")[0]
    assert flow.ticket(ticket.id).status == S.AWAITING_APPROVAL
    assert "האישור נרשם" in flow.say("treasurer", f"אשר קריאה {ticket.id}")[0]
    # and the expense of that ticket cannot be approved by the chair either
    expense = expenses.record_expense(db, world.building.id, category="אינסטלציה", amount_agorot=150_000,
                                      vendor_id=world.vendors["plumber"].id, ticket_id=ticket.id, invoice_number="1")
    db.commit()
    with pytest.raises(approvals.ApprovalError):
        approvals.approve_expense(db, expense.id, world.people["chair"].id)
    assert approvals.approve_expense(db, expense.id, world.people["treasurer"].id).status == m.ExpenseStatus.APPROVED


def test_rejection_goes_to_the_owner_and_nothing_is_ordered(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    sent = flow.say_all("chair", f"דחה קריאה {ticket.id} יקר מדי")
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and tickets.stage(db, ticket) == S.AWAITING_APPROVAL
    assert ticket.approved_by_person_id is None and ticket.assigned_vendor_id is None
    assert any(to == PHONES["admin"] and "דחה את הצעת המחיר" in text and "יקר מדי" in text for to, text in sent)
    assert not any("הזמנת עבודה" in text for text in flow.sent_to("plumber"))
    # obstacle 10: the committee adds a vendor of its own; the request for quotes reopens
    quotes.add_vendor_to_request(db, ticket.id, world.vendors["plumber2"].id, world.people["chair"].id)
    db.commit()
    assert flow.ticket(ticket.id).status == S.AWAITING_QUOTES and "נבקש הצעת מחיר" in flow.sent_to("plumber2")[0]


def test_committee_cannot_decide_a_ticket_of_another_building(flow, db, world):
    other = m.Ticket(building_id=world.other.id, category="plumbing", description="נזילה", status=S.AWAITING_APPROVAL)
    db.add(other)
    db.commit()
    assert "לא מצאתי בקשה פתוחה" in flow.say("chair", f"אשר קריאה {other.id}")[0]
    assert flow.ticket(other.id).status == S.AWAITING_APPROVAL


# ---- criterion 7: an expired licence or insurance blocks assignment; the owner is alerted -----------------
@pytest.mark.parametrize("field,reason_he", [("license_expiry", "תוקף הרישיון פג"), ("insurance_expiry", "תוקף הביטוח פג")])
def test_vendor_with_expired_document_is_not_assigned(flow, db, world, field, reason_he):
    plumber = world.vendors["plumber"]
    setattr(plumber, field, date(2026, 12, 6))                      # yesterday
    db.commit()
    sent = flow.say_all("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    assert ticket.assigned_vendor_id != plumber.id
    assert not any(to == VENDOR_PHONES["plumber"] for to, _ in sent), "the expired vendor gets nothing"
    alerts = [text for to, text in sent if to == PHONES["admin"]]
    assert len(alerts) == 1 and "אינסטלציה מהירה" in alerts[0] and reason_he in alerts[0] and "6.12.2026" in alerts[0]
    # the work goes to the next eligible plumber of the building instead (no price list -> a quote is asked)
    assert ticket.status == S.AWAITING_QUOTES
    assert [q.vendor_id for q in quotes.of_ticket(db, ticket.id)] == [world.vendors["plumber2"].id]
    assert tickets.last_event(db, ticket.id, "vendor_skipped").data_json["vendor_id"] == plumber.id
    # a direct attempt to assign is refused as well
    with pytest.raises(ValueError, match="expired"):
        triage.assign(db, ticket, plumber, approved_agorot=10_000, basis="manual")


def test_expiry_today_is_still_valid_and_no_date_does_not_block(flow, db, world):
    plumber = world.vendors["plumber"]
    plumber.license_expiry, plumber.insurance_expiry = date(2026, 12, 7), None
    db.commit()
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    assert flow.ticket().assigned_vendor_id == plumber.id


def test_no_eligible_vendor_escalates_to_the_owner(flow, db, world):
    for key in ("plumber", "plumber2"):
        world.vendors[key].insurance_expiry = date(2026, 11, 30)
    db.commit()
    sent = flow.say_all("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    assert ticket.status == S.ESCALATED and ticket.assigned_vendor_id is None
    assert any(to == PHONES["admin"] and "אין ספק זמין" in text for to, text in sent)


# ---- contract, reopening, declines --------------------------------------------------------------------
def test_contract_work_goes_straight_to_the_contract_vendor_and_needs_no_invoice(flow, db, world):
    ticket = jobs.open_ticket(db, world.building.id, category="gardening", description="הדשא בגינה לא נגזם",
                              location="גינה", reporter_person_id=world.people["owner2"].id)
    db.commit()
    assert tickets.last_event(db, ticket.id, "triage").data_json["route"] == "contract"
    assert (ticket.status, ticket.assigned_vendor_id, ticket.approved_agorot) == (S.ASSIGNED, world.vendors["gardener"].id, 0)
    assert "במסגרת חוזה השירות" in flow.sent_to("gardener")[0]
    flow.say("gardener", "אגיע ביום חמישי בבוקר")
    assert flow.ticket(ticket.id).status == S.SCHEDULED
    assert any("יום חמישי, 10.12.2026" in text and "בשעה" not in text for text in flow.sent_to("owner2")), \
        "no hour was given, so none is promised to the resident"
    done = flow.say("gardener", "בוצע")[0]
    assert "חשבונית" not in done
    flow.say("owner2", "כן")
    assert flow.ticket(ticket.id).status == S.CLOSED
    assert db.scalar(select(func.count()).select_from(m.Expense).where(m.Expense.ticket_id == ticket.id)) == 0


def test_not_fixed_reopens_without_payment(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.say("plumber", "מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע", "after.jpg")
    flow.say("plumber", "חשבונית 100 על סך 300 שקל", "inv.pdf")
    reply = flow.say_all("owner2", "לא טופל")
    ticket = flow.ticket(ticket.id)
    assert (ticket.status, ticket.reopened_count, ticket.scheduled_for) == (S.ASSIGNED, 1, None)
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 0, "reopened: nothing is paid"
    assert any(to == PHONES["owner2"] and "פתחתי מחדש" in text for to, text in reply)
    assert any(to == VENDOR_PHONES["plumber"] and "לא טופלה" in text and "בלי תשלום נוסף" in text for to, text in reply)
    # second round: fixed; the invoice that was already sent becomes the expense
    flow.say("plumber", "אגיע מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("owner2", "כן")
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.CLOSED and _expense(db, ticket.id).amount_agorot == 30_000
    assert db.get(m.Vendor, world.vendors["plumber"].id).rating == 3.0, "5.0 - 2.0 for a reopened ticket"


def test_no_answer_from_the_reporter_for_48_hours_counts_as_fixed(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.say("plumber", "מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("plumber", "חשבונית 55, 250 שקל", "inv.jpg")
    flow.advance(hours=47)
    assert completion.timeouts(db)["verified"] == 0
    flow.advance(hours=1)
    assert completion.timeouts(db)["verified"] == 1
    db.commit()
    assert flow.ticket(ticket.id).status == S.CLOSED and _expense(db, ticket.id).amount_agorot == 25_000
    assert tickets.last_event(db, ticket.id, "verified").data_json["how"] == "timeout"


def test_without_an_invoice_the_ticket_does_not_close_and_no_expense_exists(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    flow.say("plumber", "מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("owner2", "כן")
    assert flow.ticket(ticket.id).status == S.VERIFIED
    assert db.scalar(select(func.count()).select_from(m.Expense)) == 0, "obstacle 9: no invoice, nothing to pay"
    flow.advance(hours=73)
    assert flow.job("ticket_sla_watch")["verified_and_invoices"]["invoice_reminders"] == 1
    assert "עדיין לא קיבלנו חשבונית" in flow.sent_to("plumber")[-1]
    flow.say("plumber", "הנה החשבונית, 310 שקל", "inv.pdf")
    assert flow.ticket(ticket.id).status == S.CLOSED and _expense(db, ticket.id).amount_agorot == 31_000


def test_invoice_above_the_approved_amount_waits_for_the_committee(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    flow.say("chair", f"אשר קריאה {ticket.id}")
    flow.say("plumber", "מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("plumber", "חשבונית 812 על סך 1,650 ש\"ח", "inv.pdf")
    sent = flow.say_all("owner2", "כן")
    expense = _expense(db, ticket.id)
    assert (expense.amount_agorot, expense.status) == (165_000, m.ExpenseStatus.PENDING_APPROVAL)
    assert any(to == PHONES["chair"] and "גבוה מהסכום שאושר מראש (1,200.00 ₪)" in text for to, text in sent)
    assert any(to == PHONES["admin"] and "גבוהה מהסכום שאושר" in text for to, text in sent)


def test_vendor_declines_a_work_order(flow, db, world):
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    ticket = flow.ticket()
    sent = flow.say_all("plumber", "לא יכול השבוע")
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.ESCALATED and ticket.assigned_vendor_id is None
    assert any(to == PHONES["admin"] and "נדרש שיבוץ מחדש" in text for to, text in sent)
    # the owner assigns another plumber in the dashboard
    triage.assign_manually(db, ticket.id, world.vendors["plumber2"].id, world.people["admin"].id)
    db.commit()
    assert flow.ticket(ticket.id).status == S.ASSIGNED and "הזמנת עבודה" in flow.sent_to("plumber2")[-1]


def test_offboarding_building_opens_no_commitment_above_the_instant_limit(flow, db, world):
    world.building.status = m.BuildingStatus.OFFBOARDING
    db.commit()
    sent = flow.say_all("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    assert flow.ticket().status == S.ESCALATED and db.scalar(select(func.count()).select_from(m.Quote)) == 0
    assert any(to == PHONES["admin"] and "סיום התקשרות" in text for to, text in sent)
    flow.say("owner2", "הברז בחדר האשפה נוזל, צריך החלפת ברז")
    assert flow.ticket().status == S.ASSIGNED, "work under the instant limit continues until the end date"


def test_history_estimate_uses_the_median_of_past_invoices(db, world):
    for amount in (20_000, 90_000, 40_000):
        old = m.Ticket(building_id=world.building.id, category="electric", description="תיקון", status=S.CLOSED,
                       closed_at=tickets.utcnow() - timedelta(days=30))
        db.add(old)
        db.flush()
        db.add(m.Expense(building_id=world.building.id, ticket_id=old.id, category="חשמל", amount_agorot=amount))
    new = m.Ticket(building_id=world.building.id, category="electric", description="מנורה בלובי", status=S.NEW)
    db.add(new)
    db.flush()
    decision = triage.decide(db, new)
    assert (decision.route, decision.estimate_agorot, decision.basis) == ("instant", 40_000, "history")


def test_cancelling_a_ticket_tells_the_vendors_and_the_reporter(flow, db, world):
    flow.say("owner2", "נזילה בחניון, צריך החלפת קו ראשי")
    ticket = flow.ticket()
    flow.say("plumber", "4800 כולל מעמ")
    jobs.cancel_ticket(db, ticket.id, world.people["chair"].id, "הבעיה נפתרה מעצמה")
    db.commit()
    ticket = flow.ticket(ticket.id)
    assert ticket.status == S.CANCELLED and ticket.closed_at is not None
    for vendor in ("plumber", "plumber2", "plumber3"):
        assert "הקריאה בוטלה" in flow.sent_to(vendor)[-1], vendor
    assert "הקריאה בוטלה" in flow.sent_to("owner2")[-1]
    assert all(q.status in (m.QuoteStatus.RECEIVED, m.QuoteStatus.NO_RESPONSE) for q in quotes.of_ticket(db, ticket.id))
    assert quotes.followups(db) == {"reminded": 0, "no_response": 0}
    with pytest.raises(tickets.TransitionError):
        jobs.cancel_ticket(db, ticket.id, world.people["chair"].id)


def test_expense_is_not_auto_approved_when_the_approver_left_the_committee(flow, db, world):
    flow.say("owner2", "יש נזילה בחדר מדרגות קומה 2, צריך החלפת צינור")
    ticket = flow.ticket()
    flow.say("plumber", "1200 כולל מעמ")
    flow.say("chair", f"אשר קריאה {ticket.id}")
    member = db.scalars(select(m.CommitteeMember).where(m.CommitteeMember.person_id == world.people["chair"].id)).one()
    member.can_approve = False                                  # the chair stepped down before the work was done
    db.commit()
    flow.say("plumber", "מחר ב-9")
    flow.advance(days=1)
    flow.say("plumber", "בוצע")
    flow.say("plumber", "חשבונית 31", "inv.pdf")
    flow.say("owner2", "כן")
    expense = _expense(db, ticket.id)
    assert flow.ticket(ticket.id).status == S.CLOSED and expense.status == m.ExpenseStatus.PENDING_APPROVAL
    assert any(f"אשר הוצאה {expense.id}" in text for text in flow.sent_to("treasurer"))
