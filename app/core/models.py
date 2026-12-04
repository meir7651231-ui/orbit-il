"""The full data model of plan section 5.3, plus the additions listed in docs/changes.md.

Conventions:
- every table has id, created_at, updated_at (from Base);
- money is INTEGER agorot; timestamps are UTC (UTCDateTime), shown in Asia/Jerusalem;
- operational tables carry building_id; child tables without it (allocations, events,
  quotes, messages...) are scoped through their parent row;
- enum-like columns are validated in Python (no DB CHECK), so adding a value later
  needs no migration on SQLite or PostgreSQL;
- models with __audited__ = True are money or legal records: every insert, update and
  delete is written to audit_log automatically (app/core/audit.py).
"""
from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    true,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, UTCDateTime
from app.core.timeutil import utcnow


def _enum(cls: type[StrEnum]) -> SAEnum:
    return SAEnum(cls, values_callable=lambda e: [m.value for m in e], native_enum=False,
                  validate_strings=True, length=32, name=cls.__name__.lower())


def _fk(target: str, **kw) -> Mapped[int]:
    return mapped_column(ForeignKey(target), index=True, **kw)


# ----------------------------------------------------------------------------
# Enumerations
# ----------------------------------------------------------------------------
class BylawsType(StrEnum):
    STANDARD = "standard"
    AGREED = "agreed"


class FeeMethod(StrEnum):
    FIXED = "fixed"
    BY_AREA = "by_area"


class BuildingStatus(StrEnum):
    LEAD = "lead"
    ONBOARDING = "onboarding"
    ACTIVE = "active"
    OFFBOARDING = "offboarding"
    CLOSED = "closed"


class CommsLevel(StrEnum):
    ALL = "all"
    ESSENTIAL_ONLY = "essential_only"


class UnitRole(StrEnum):
    OWNER = "owner"
    TENANT = "tenant"


class CommitteeRole(StrEnum):
    CHAIR = "chair"
    TREASURER = "treasurer"
    MEMBER = "member"


class UserRole(StrEnum):
    ADMIN = "admin"
    COMMITTEE = "committee"
    OWNER_VIEWER = "owner_viewer"


class AgreementType(StrEnum):
    MANAGEMENT = "management"
    PRIVACY_NOTICE_VERSION = "privacy_notice_version"
    VENDOR_TERMS = "vendor_terms"


class ChargeType(StrEnum):
    MONTHLY = "monthly"
    SPECIAL = "special"
    OPENING_BALANCE = "opening_balance"
    INTEREST = "interest"


class ChargeStatus(StrEnum):
    OPEN = "open"
    PARTIAL = "partial"
    PAID = "paid"
    CANCELLED = "cancelled"


class PaymentMethod(StrEnum):
    CARD = "card"
    BIT = "bit"
    BANK_TRANSFER = "bank_transfer"
    CASH_REPORTED = "cash_reported"
    CHEQUE = "cheque"


class PaymentSource(StrEnum):
    WEBHOOK = "webhook"
    BANK_MATCH = "bank_match"
    MANUAL = "manual"


class MandateStatus(StrEnum):
    ACTIVE = "active"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BankMatchStatus(StrEnum):
    UNMATCHED = "unmatched"
    AUTO = "auto"
    MANUAL = "manual"
    IGNORED = "ignored"


class ExpenseStatus(StrEnum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    IN_PAYMENT_BATCH = "in_payment_batch"
    PAID = "paid"


class PaymentBatchStatus(StrEnum):
    SENT_TO_COMMITTEE = "sent_to_committee"
    EXECUTED = "executed"


class Trade(StrEnum):
    CLEANING = "cleaning"
    GARDENING = "gardening"
    ELEVATOR = "elevator"
    PLUMBING = "plumbing"
    ELECTRIC = "electric"
    LOCKSMITH = "locksmith"
    OTHER = "other"


class TicketUrgency(StrEnum):
    NORMAL = "normal"
    URGENT = "urgent"
    EMERGENCY = "emergency"


class TicketStatus(StrEnum):
    NEW = "new"
    TRIAGED = "triaged"
    AWAITING_QUOTES = "awaiting_quotes"
    AWAITING_APPROVAL = "awaiting_approval"
    ASSIGNED = "assigned"
    SCHEDULED = "scheduled"
    IN_PROGRESS = "in_progress"
    DONE_BY_VENDOR = "done_by_vendor"
    VERIFIED = "verified"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    ESCALATED = "escalated"


class QuoteStatus(StrEnum):
    REQUESTED = "requested"
    RECEIVED = "received"
    NO_RESPONSE = "no_response"
    CHOSEN = "chosen"
    REJECTED = "rejected"


class DispatchChannel(StrEnum):
    WHATSAPP = "whatsapp"
    VOICE = "voice"


class DispatchResult(StrEnum):
    ACCEPTED = "accepted"
    NO_ANSWER = "no_answer"
    DECLINED = "declined"


class CounterpartType(StrEnum):
    RESIDENT = "resident"
    VENDOR = "vendor"
    COMMITTEE = "committee"


class HandoffStatus(StrEnum):
    NONE = "none"
    PENDING = "pending"
    TAKEN = "taken"


class MessageDirection(StrEnum):
    IN = "in"
    OUT = "out"


class OutboxKind(StrEnum):
    TEXT = "text"
    TEMPLATE = "template"
    DOCUMENT = "document"


class OutboxStatus(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    # ADDITION (package 4, docs/changes.md): not sent because the recipient wrote "הסר"
    # (persons.comms_level = essential_only) and the message is not an essential one.
    SUPPRESSED = "suppressed"


class OutboxPriority(StrEnum):
    NORMAL = "normal"
    EMERGENCY = "emergency"


class DebtStage(StrEnum):
    REMINDER1 = "reminder1"
    REMINDER2 = "reminder2"
    NOTICE = "notice"
    PERSONAL = "personal"
    WARNING_LETTER = "warning_letter"
    CLAIM_READY = "claim_ready"
    CLOSED = "closed"


class ReportStatus(StrEnum):
    DRAFT = "draft"
    BLOCKED = "blocked"
    REVIEWED = "reviewed"
    SENT = "sent"


class JobStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class DocumentType(StrEnum):
    """Documents uploaded by the committee (claim file items 5-8, 12 and general)."""
    FEE_RESOLUTION = "fee_resolution"                  # claim file item 5
    COMMITTEE_APPOINTMENT = "committee_appointment"    # item 6
    AGREED_BYLAWS = "agreed_bylaws"                    # item 7
    LAND_REGISTRY_EXTRACT = "land_registry_extract"    # item 8
    DELIVERY_PROOF = "delivery_proof"                  # item 12
    OTHER = "other"


# ----------------------------------------------------------------------------
# Buildings, units, people
# ----------------------------------------------------------------------------
class Building(Base):
    __tablename__ = "buildings"
    __audited__ = True

    name: Mapped[str] = mapped_column(String(200))
    address: Mapped[str] = mapped_column(String(300))
    city: Mapped[str] = mapped_column(String(100))
    gush: Mapped[str | None] = mapped_column(String(20))
    helka: Mapped[str | None] = mapped_column(String(20))
    units_count: Mapped[int] = mapped_column(Integer, default=0)
    has_elevator: Mapped[bool] = mapped_column(Boolean, default=False)
    bylaws_type: Mapped[BylawsType] = mapped_column(_enum(BylawsType), default=BylawsType.STANDARD)
    fee_method: Mapped[FeeMethod] = mapped_column(_enum(FeeMethod), default=FeeMethod.FIXED)
    bank_name: Mapped[str | None] = mapped_column(String(100))
    bank_branch: Mapped[str | None] = mapped_column(String(20))
    bank_account: Mapped[str | None] = mapped_column(String(40))
    payment_provider_account_ref: Mapped[str | None] = mapped_column(String(200))
    instant_limit_agorot: Mapped[int] = mapped_column(Integer, default=50_000)
    quotes_limit_agorot: Mapped[int] = mapped_column(Integer, default=300_000)
    emergency_limit_agorot: Mapped[int] = mapped_column(Integer, default=150_000)
    late_interest_basis: Mapped[str | None] = mapped_column(Text)
    main_water_valve_note: Mapped[str | None] = mapped_column(Text)
    emergency_numbers_json: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[BuildingStatus] = mapped_column(_enum(BuildingStatus), default=BuildingStatus.LEAD, index=True)
    start_date: Mapped[date | None] = mapped_column(Date)
    free_until: Mapped[date | None] = mapped_column(Date)
    fee_per_unit_agorot: Mapped[int] = mapped_column(Integer, default=3_900)
    min_fee_agorot: Mapped[int] = mapped_column(Integer, default=59_000)
    # ADDITIONS (package 8, migration 0005): the end of the engagement (plan 4.8, 2.6)
    offboarding_notice_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    end_date: Mapped[date | None] = mapped_column(Date)             # the last day of service
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    anonymized_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # ADDITIONS to 5.3 by package 3 (docs/changes.md, migration 0002):
    # total monthly budget that the by_area method splits between the units
    monthly_budget_agorot: Mapped[int | None] = mapped_column(Integer)
    # balance of the building's bank account just before the first imported bank line
    opening_bank_balance_agorot: Mapped[int | None] = mapped_column(Integer)

    units: Mapped[list[Unit]] = relationship(back_populates="building", order_by="Unit.id")
    committee_members: Mapped[list[CommitteeMember]] = relationship(back_populates="building")


class Unit(Base):
    __tablename__ = "units"
    __audited__ = True
    __table_args__ = (UniqueConstraint("building_id", "number"),)

    building_id: Mapped[int] = _fk("buildings.id")
    number: Mapped[str] = mapped_column(String(20))
    floor: Mapped[int | None] = mapped_column(Integer)
    area_sqm: Mapped[float | None] = mapped_column(Numeric(8, 2, asdecimal=False))
    monthly_fee_agorot: Mapped[int] = mapped_column(Integer, default=0)
    opening_balance_agorot: Mapped[int] = mapped_column(Integer, default=0)   # positive = debt
    notes: Mapped[str | None] = mapped_column(Text)
    # ADDITION (package 9, migration 0006): a unit that was taken out of use (entered by mistake,
    # merged into another unit). It gets no new charges and is not counted for the management fee;
    # its past charges, payments and statement stay exactly as they are.
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    building: Mapped[Building] = relationship(back_populates="units")
    unit_persons: Mapped[list[UnitPerson]] = relationship(back_populates="unit")


class Person(Base):
    __tablename__ = "persons"

    full_name: Mapped[str] = mapped_column(String(200))
    phone_e164: Mapped[str | None] = mapped_column(String(20), unique=True)
    email: Mapped[str | None] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(8), default="he")
    whatsapp_opt_in_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    comms_level: Mapped[CommsLevel] = mapped_column(_enum(CommsLevel), default=CommsLevel.ALL)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)


class UnitPerson(Base):
    __tablename__ = "unit_persons"

    unit_id: Mapped[int] = _fk("units.id")
    person_id: Mapped[int] = _fk("persons.id")
    role: Mapped[UnitRole] = mapped_column(_enum(UnitRole))
    is_payer: Mapped[bool] = mapped_column(Boolean, default=False)
    from_date: Mapped[date | None] = mapped_column(Date)
    to_date: Mapped[date | None] = mapped_column(Date)

    unit: Mapped[Unit] = relationship(back_populates="unit_persons")
    person: Mapped[Person] = relationship()


class CommitteeMember(Base):
    __tablename__ = "committee_members"
    __table_args__ = (UniqueConstraint("building_id", "person_id"),)

    building_id: Mapped[int] = _fk("buildings.id")
    person_id: Mapped[int] = _fk("persons.id")
    role: Mapped[CommitteeRole] = mapped_column(_enum(CommitteeRole), default=CommitteeRole.MEMBER)
    can_approve: Mapped[bool] = mapped_column(Boolean, default=True)
    is_bank_signatory: Mapped[bool] = mapped_column(Boolean, default=False)

    building: Mapped[Building] = relationship(back_populates="committee_members")
    person: Mapped[Person] = relationship()


class User(Base):
    """A person who may log in to the dashboard. Login is by a one-time code sent to
    WhatsApp (otp_* columns); see app/core/auth.py."""
    __tablename__ = "users"

    person_id: Mapped[int] = mapped_column(ForeignKey("persons.id"), unique=True)
    role: Mapped[UserRole] = mapped_column(_enum(UserRole))
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    otp_hash: Mapped[str | None] = mapped_column(String(128))
    otp_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    otp_attempts: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # ADDITION (package 6, docs/changes.md): session tokens issued at or before this moment are
    # refused. Set on logout and on deactivation, so a session can be revoked from the server.
    sessions_valid_from: Mapped[datetime | None] = mapped_column(UTCDateTime)

    person: Mapped[Person] = relationship()


# ----------------------------------------------------------------------------
# Agreements, assembly, uploaded documents
# ----------------------------------------------------------------------------
class AssemblyResolution(Base):
    __tablename__ = "assembly_resolutions"

    building_id: Mapped[int] = _fk("buildings.id")
    held_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    subject: Mapped[str] = mapped_column(String(300))
    votes_for_units_json: Mapped[list | dict | None] = mapped_column(JSON)
    share_for_pct: Mapped[float | None] = mapped_column(Numeric(6, 2, asdecimal=False))
    required_pct: Mapped[float] = mapped_column(Numeric(6, 2, asdecimal=False), default=66.67)
    passed: Mapped[bool | None] = mapped_column(Boolean)
    protocol_file_path: Mapped[str | None] = mapped_column(String(500))


class Agreement(Base):
    __tablename__ = "agreements"
    __audited__ = True

    # building_id is empty for company-wide records (a privacy notice version, vendor terms).
    building_id: Mapped[int | None] = _fk("buildings.id", nullable=True)
    type: Mapped[AgreementType] = mapped_column(_enum(AgreementType))
    version: Mapped[str] = mapped_column(String(40))
    signed_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    file_path: Mapped[str | None] = mapped_column(String(500))
    assembly_resolution_id: Mapped[int | None] = _fk("assembly_resolutions.id", nullable=True)


class Document(Base):
    """ADDITION to 5.3 (docs/changes.md): files the committee uploads, mainly for a
    debt claim file: land-registry extract, agreed bylaws, fee resolution, committee
    appointment protocol, registered-mail delivery proof."""
    __tablename__ = "documents"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    unit_id: Mapped[int | None] = _fk("units.id", nullable=True)
    debt_case_id: Mapped[int | None] = _fk("debt_cases.id", nullable=True)
    doc_type: Mapped[DocumentType] = mapped_column(_enum(DocumentType), index=True)
    title: Mapped[str | None] = mapped_column(String(300))
    file_path: Mapped[str] = mapped_column(String(500))
    original_filename: Mapped[str | None] = mapped_column(String(300))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    uploaded_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    notes: Mapped[str | None] = mapped_column(Text)


# ----------------------------------------------------------------------------
# Money in: charges, payments, receipts, bank
# ----------------------------------------------------------------------------
class Charge(Base):
    __tablename__ = "charges"
    __audited__ = True
    __table_args__ = (Index("ix_charges_building_unit_period", "building_id", "unit_id", "period"),)

    building_id: Mapped[int] = _fk("buildings.id")
    unit_id: Mapped[int] = _fk("units.id")
    period: Mapped[str] = mapped_column(String(7))            # YYYY-MM
    type: Mapped[ChargeType] = mapped_column(_enum(ChargeType), default=ChargeType.MONTHLY)
    amount_agorot: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[ChargeStatus] = mapped_column(_enum(ChargeStatus), default=ChargeStatus.OPEN, index=True)
    description: Mapped[str | None] = mapped_column(String(300))


class Payment(Base):
    __tablename__ = "payments"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    unit_id: Mapped[int | None] = _fk("units.id", nullable=True)
    payer_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    amount_agorot: Mapped[int] = mapped_column(Integer)
    fee_agorot: Mapped[int] = mapped_column(Integer, default=0)
    method: Mapped[PaymentMethod] = mapped_column(_enum(PaymentMethod))
    provider_payment_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    source: Mapped[PaymentSource] = mapped_column(_enum(PaymentSource))
    receipt_id: Mapped[int | None] = mapped_column(
        ForeignKey("receipts.id", use_alter=True, name="fk_payments_receipt_id_receipts"), nullable=True)
    # ADDITION (package 3, migration 0002): the bank line in which the clearing company
    # paid out this card/Bit payment. No FK constraint on purpose (bank_transactions already
    # points at payments; a second circular constraint is not worth it); kept right in code.
    settled_bank_transaction_id: Mapped[int | None] = mapped_column(Integer, index=True)


class PaymentAllocation(Base):
    __tablename__ = "payment_allocations"
    __audited__ = True

    payment_id: Mapped[int] = _fk("payments.id")
    # CHANGE (package 3, migration 0002): empty charge_id = money not yet assigned to a
    # charge (the unit's credit balance). The allocations of a payment always sum to it.
    charge_id: Mapped[int | None] = _fk("charges.id", nullable=True)
    amount_agorot: Mapped[int] = mapped_column(Integer)


class RecurringMandate(Base):
    __tablename__ = "recurring_mandates"
    __audited__ = True
    __audit_masked__ = ("provider_token",)

    unit_id: Mapped[int] = _fk("units.id")
    person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    provider_token: Mapped[str] = mapped_column(String(200))
    status: Mapped[MandateStatus] = mapped_column(_enum(MandateStatus), default=MandateStatus.ACTIVE)
    last_charged_period: Mapped[str | None] = mapped_column(String(7))
    fail_count: Mapped[int] = mapped_column(Integer, default=0)


class Receipt(Base):
    __tablename__ = "receipts"
    __audited__ = True
    __table_args__ = (UniqueConstraint("building_id", "number"),)

    building_id: Mapped[int] = _fk("buildings.id")
    number: Mapped[int] = mapped_column(Integer)     # running per building, no gaps
    payment_id: Mapped[int] = _fk("payments.id")
    file_path: Mapped[str | None] = mapped_column(String(500))
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class BankTransaction(Base):
    __tablename__ = "bank_transactions"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    value_date: Mapped[date] = mapped_column(Date)
    amount_agorot: Mapped[int] = mapped_column(Integer)      # positive = credit
    description: Mapped[str | None] = mapped_column(String(500))
    reference: Mapped[str | None] = mapped_column(String(100))
    balance_after_agorot: Mapped[int | None] = mapped_column(Integer)
    import_batch_id: Mapped[str | None] = mapped_column(String(64), index=True)
    match_status: Mapped[BankMatchStatus] = mapped_column(_enum(BankMatchStatus), default=BankMatchStatus.UNMATCHED, index=True)
    matched_payment_id: Mapped[int | None] = _fk("payments.id", nullable=True)
    matched_expense_id: Mapped[int | None] = _fk("expenses.id", nullable=True)


# ----------------------------------------------------------------------------
# Money out: expenses, payment batches
# ----------------------------------------------------------------------------
class Expense(Base):
    __tablename__ = "expenses"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)
    category: Mapped[str] = mapped_column(String(60))
    amount_agorot: Mapped[int] = mapped_column(Integer)
    vat_included: Mapped[bool] = mapped_column(Boolean, default=True)
    invoice_number: Mapped[str | None] = mapped_column(String(60))
    invoice_file_path: Mapped[str | None] = mapped_column(String(500))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[ExpenseStatus] = mapped_column(_enum(ExpenseStatus), default=ExpenseStatus.PENDING_APPROVAL, index=True)
    approved_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class PaymentBatch(Base):
    __tablename__ = "payment_batches"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    total_agorot: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[PaymentBatchStatus] = mapped_column(_enum(PaymentBatchStatus), default=PaymentBatchStatus.SENT_TO_COMMITTEE)
    items_json: Mapped[list | dict | None] = mapped_column(JSON)
    executed_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)


# ----------------------------------------------------------------------------
# Vendors
# ----------------------------------------------------------------------------
class Vendor(Base):
    __tablename__ = "vendors"

    name: Mapped[str] = mapped_column(String(200))
    trade: Mapped[Trade] = mapped_column(_enum(Trade), index=True)
    phone_e164: Mapped[str | None] = mapped_column(String(20), index=True)
    license_number: Mapped[str | None] = mapped_column(String(60))
    license_expiry: Mapped[date | None] = mapped_column(Date)
    insurance_expiry: Mapped[date | None] = mapped_column(Date)
    price_list_json: Mapped[dict | list | None] = mapped_column(JSON)
    night_callout_agorot: Mapped[int | None] = mapped_column(Integer)
    rating: Mapped[float | None] = mapped_column(Numeric(3, 2, asdecimal=False))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # ADDITION to 5.3 (docs/changes.md): willing to take calls on Shabbat and holidays.
    available_shabbat_holidays: Mapped[bool] = mapped_column(Boolean, default=False)


class BuildingVendor(Base):
    __tablename__ = "building_vendors"

    building_id: Mapped[int] = _fk("buildings.id")
    vendor_id: Mapped[int] = _fk("vendors.id")
    trade: Mapped[Trade] = mapped_column(_enum(Trade))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    is_on_call: Mapped[bool] = mapped_column(Boolean, default=False)
    on_call_priority: Mapped[int | None] = mapped_column(Integer)
    contract_file_path: Mapped[str | None] = mapped_column(String(500))
    contract_monthly_agorot: Mapped[int | None] = mapped_column(Integer)
    contract_end_date: Mapped[date | None] = mapped_column(Date)

    vendor: Mapped[Vendor] = relationship()


# ----------------------------------------------------------------------------
# Tickets
# ----------------------------------------------------------------------------
class Ticket(Base):
    __tablename__ = "tickets"

    building_id: Mapped[int] = _fk("buildings.id")
    reporter_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    category: Mapped[str] = mapped_column(String(40))
    urgency: Mapped[TicketUrgency] = mapped_column(_enum(TicketUrgency), default=TicketUrgency.NORMAL)
    location: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[TicketStatus] = mapped_column(_enum(TicketStatus), default=TicketStatus.NEW, index=True)
    assigned_vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    estimated_agorot: Mapped[int | None] = mapped_column(Integer)
    approved_agorot: Mapped[int | None] = mapped_column(Integer)
    approved_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(UTCDateTime)
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reopened_count: Mapped[int] = mapped_column(Integer, default=0)
    parent_ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)


class TicketEvent(Base):
    __tablename__ = "ticket_events"

    ticket_id: Mapped[int] = _fk("tickets.id")
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    actor: Mapped[str] = mapped_column(String(60), default="system")   # system | person:<id> | vendor:<id>
    type: Mapped[str] = mapped_column(String(60))
    data_json: Mapped[dict | list | None] = mapped_column(JSON)


class Quote(Base):
    __tablename__ = "quotes"

    ticket_id: Mapped[int] = _fk("tickets.id")
    vendor_id: Mapped[int] = _fk("vendors.id")
    amount_agorot: Mapped[int | None] = mapped_column(Integer)
    includes_vat: Mapped[bool | None] = mapped_column(Boolean)
    eta_date: Mapped[date | None] = mapped_column(Date)
    warranty_text: Mapped[str | None] = mapped_column(String(300))
    raw_message_id: Mapped[int | None] = _fk("messages.id", nullable=True)
    status: Mapped[QuoteStatus] = mapped_column(_enum(QuoteStatus), default=QuoteStatus.REQUESTED)


class RecurringTask(Base):
    __tablename__ = "recurring_tasks"

    building_id: Mapped[int] = _fk("buildings.id")
    title: Mapped[str] = mapped_column(String(200))
    trade: Mapped[Trade | None] = mapped_column(_enum(Trade))
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    rrule: Mapped[str] = mapped_column(String(200))
    next_due: Mapped[date | None] = mapped_column(Date)
    last_done_ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)
    # ADDITION (package 9, migration 0006): a paused task opens no tickets until it is resumed.
    paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class EmergencyDispatch(Base):
    __tablename__ = "emergency_dispatches"

    ticket_id: Mapped[int] = _fk("tickets.id")
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    channel: Mapped[DispatchChannel] = mapped_column(_enum(DispatchChannel))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    result: Mapped[DispatchResult | None] = mapped_column(_enum(DispatchResult))
    escalated_to: Mapped[str | None] = mapped_column(String(100))


# ----------------------------------------------------------------------------
# Conversations and messaging
# ----------------------------------------------------------------------------
class Conversation(Base):
    __tablename__ = "conversations"

    person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    phone_e164: Mapped[str | None] = mapped_column(String(20), index=True)   # unidentified sender
    building_id: Mapped[int | None] = _fk("buildings.id", nullable=True)
    counterpart_type: Mapped[CounterpartType] = mapped_column(_enum(CounterpartType), default=CounterpartType.RESIDENT)
    state_json: Mapped[dict | None] = mapped_column(JSON)
    last_inbound_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    handoff_status: Mapped[HandoffStatus] = mapped_column(_enum(HandoffStatus), default=HandoffStatus.NONE, index=True)


class Message(Base):
    __tablename__ = "messages"

    conversation_id: Mapped[int] = _fk("conversations.id")
    direction: Mapped[MessageDirection] = mapped_column(_enum(MessageDirection))
    body: Mapped[str | None] = mapped_column(Text)
    media_path: Mapped[str | None] = mapped_column(String(500))
    template_name: Mapped[str | None] = mapped_column(String(100))
    provider_message_id: Mapped[str | None] = mapped_column(String(200), unique=True)
    llm_tool_calls_json: Mapped[list | dict | None] = mapped_column(JSON)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=utcnow)
    delivery_status: Mapped[str | None] = mapped_column(String(20))


class Outbox(Base):
    """Outgoing message queue. 5.3 columns: to_phone, kind, payload_json, status,
    attempts. The rest are additions (docs/changes.md) that implement the
    proactive-message window and delivery tracking."""
    __tablename__ = "outbox"
    __table_args__ = (Index("ix_outbox_status_not_before", "status", "not_before"),)

    to_phone: Mapped[str] = mapped_column(String(20), index=True)
    kind: Mapped[OutboxKind] = mapped_column(_enum(OutboxKind))
    payload_json: Mapped[dict] = mapped_column(JSON)
    status: Mapped[OutboxStatus] = mapped_column(_enum(OutboxStatus), default=OutboxStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # additions
    building_id: Mapped[int | None] = _fk("buildings.id", nullable=True)
    priority: Mapped[OutboxPriority] = mapped_column(_enum(OutboxPriority), default=OutboxPriority.NORMAL)
    proactive: Mapped[bool] = mapped_column(Boolean, default=True)
    not_before: Mapped[datetime | None] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    provider_message_id: Mapped[str | None] = mapped_column(String(200), index=True)
    delivery_status: Mapped[str | None] = mapped_column(String(20))
    last_error: Mapped[str | None] = mapped_column(Text)
    # ADDITION (package 4, migration 0003): an essential message (billing, emergency, a reply
    # the person asked for) is sent even to a person whose comms_level is essential_only.
    essential: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


# ----------------------------------------------------------------------------
# Debt handling
# ----------------------------------------------------------------------------
class DebtCase(Base):
    __tablename__ = "debt_cases"
    __audited__ = True

    building_id: Mapped[int] = _fk("buildings.id")
    unit_id: Mapped[int] = _fk("units.id")
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    stage: Mapped[DebtStage] = mapped_column(_enum(DebtStage), default=DebtStage.REMINDER1, index=True)
    stage_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    total_agorot: Mapped[int] = mapped_column(Integer, default=0)
    frozen_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_reason: Mapped[str | None] = mapped_column(String(200))


class DebtAction(Base):
    __tablename__ = "debt_actions"
    __audited__ = True

    debt_case_id: Mapped[int] = _fk("debt_cases.id")
    stage: Mapped[DebtStage] = mapped_column(_enum(DebtStage))
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    document_file_path: Mapped[str | None] = mapped_column(String(500))
    approved_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    delivery_proof: Mapped[str | None] = mapped_column(String(500))


class PaymentPlan(Base):
    __tablename__ = "payment_plans"
    __audited__ = True

    debt_case_id: Mapped[int] = _fk("debt_cases.id")
    installments_json: Mapped[list | dict] = mapped_column(JSON)
    approved_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active")


# ----------------------------------------------------------------------------
# Reports, company invoices, leads
# ----------------------------------------------------------------------------
class MonthlyReport(Base):
    __tablename__ = "monthly_reports"
    __table_args__ = (UniqueConstraint("building_id", "period"),)

    building_id: Mapped[int] = _fk("buildings.id")
    period: Mapped[str] = mapped_column(String(7))
    status: Mapped[ReportStatus] = mapped_column(_enum(ReportStatus), default=ReportStatus.DRAFT)
    committee_pdf_path: Mapped[str | None] = mapped_column(String(500))
    residents_pdf_path: Mapped[str | None] = mapped_column(String(500))
    totals_json: Mapped[dict | None] = mapped_column(JSON)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class CompanyInvoice(Base):
    __tablename__ = "company_invoices"
    __audited__ = True
    __table_args__ = (UniqueConstraint("building_id", "period"),)

    building_id: Mapped[int] = _fk("buildings.id")
    period: Mapped[str] = mapped_column(String(7))
    amount_agorot: Mapped[int] = mapped_column(Integer)
    vat_agorot: Mapped[int] = mapped_column(Integer, default=0)
    provider_doc_id: Mapped[str | None] = mapped_column(String(100))
    pdf_path: Mapped[str | None] = mapped_column(String(500))
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Lead(Base):
    __tablename__ = "leads"

    contact_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(30))
    address: Mapped[str | None] = mapped_column(String(300))
    units_count: Mapped[int | None] = mapped_column(Integer)
    current_manager: Mapped[str | None] = mapped_column(String(200))
    current_fee_agorot: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="new")
    source: Mapped[str | None] = mapped_column(String(60))
    quote_pdf_path: Mapped[str | None] = mapped_column(String(500))
    # ADDITIONS (package 8, migration 0005; proposed by package 7): consent to be called back, and contact details
    consent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    consent_version: Mapped[str | None] = mapped_column(String(40))
    notes: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    do_not_contact_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


# ----------------------------------------------------------------------------
# Infrastructure
# ----------------------------------------------------------------------------
class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)

    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(60), default="system")
    action: Mapped[str] = mapped_column(String(60))
    entity: Mapped[str] = mapped_column(String(60))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    before_json: Mapped[dict | None] = mapped_column(JSON)
    after_json: Mapped[dict | None] = mapped_column(JSON)
    ip: Mapped[str | None] = mapped_column(String(60))
    # addition (docs/changes.md): lets the dashboard filter the log per building
    building_id: Mapped[int | None] = mapped_column(Integer, index=True)


class Job(Base):
    __tablename__ = "jobs"

    name: Mapped[str] = mapped_column(String(100), index=True)
    run_key: Mapped[str] = mapped_column(String(200), unique=True)   # e.g. monthly_charges:2027-01
    status: Mapped[JobStatus] = mapped_column(_enum(JobStatus), default=JobStatus.RUNNING)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error: Mapped[str | None] = mapped_column(Text)


# ----------------------------------------------------------------------------
# ADDITIONS (package 10, migrations 0007 and 0008; docs/changes.md, docs/wp10-handoff.md)
# Status-like columns are plain strings validated in Python (app.intake, app.foresight).
# These tables are not __audited__: every decision on them is written with audit.record().
# ----------------------------------------------------------------------------
class MailAddress(Base):
    """The inbound e-mail address of a building: <token>@<INBOUND_EMAIL_DOMAIN>."""
    __tablename__ = "mail_addresses"

    building_id: Mapped[int] = mapped_column(ForeignKey("buildings.id"), unique=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class MailSender(Base):
    """A sender (address) or sending domain ("@example.co.il") that the owner or the committee
    approved for ONE building. Only mail from these is processed automatically."""
    __tablename__ = "mail_senders"
    __table_args__ = (UniqueConstraint("building_id", "pattern"),)

    building_id: Mapped[int] = _fk("buildings.id")
    pattern: Mapped[str] = mapped_column(String(200))             # lower case: "bills@example.co.il" or "@example.co.il"
    label: Mapped[str | None] = mapped_column(String(200))
    utility: Mapped[str | None] = mapped_column(String(20))       # app.intake.UTILITIES
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    approved_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class MailMessage(Base):
    """One received e-mail. The original is kept as a file; nothing in it is ever executed."""
    __tablename__ = "mail_messages"
    __table_args__ = (UniqueConstraint("building_id", "provider_message_id"),)

    building_id: Mapped[int] = _fk("buildings.id")
    provider_message_id: Mapped[str] = mapped_column(String(300))
    recipient: Mapped[str] = mapped_column(String(300))
    envelope_sender: Mapped[str | None] = mapped_column(String(300))
    from_address: Mapped[str | None] = mapped_column(String(300))
    from_name: Mapped[str | None] = mapped_column(String(300))
    subject: Mapped[str | None] = mapped_column(String(500))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    original_file_path: Mapped[str | None] = mapped_column(String(500))
    # received | quarantined | needs_review | processed | rejected
    status: Mapped[str] = mapped_column(String(20), default="received", index=True)
    kind: Mapped[str | None] = mapped_column(String(20))          # bill | notice | other
    reason: Mapped[str | None] = mapped_column(Text)              # Hebrew: why it waits for a person
    auth_json: Mapped[dict | None] = mapped_column(JSON)
    decided_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class MailAttachment(Base):
    __tablename__ = "mail_attachments"

    message_id: Mapped[int] = _fk("mail_messages.id")
    building_id: Mapped[int] = _fk("buildings.id")
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    file_path: Mapped[str | None] = mapped_column(String(500))    # None: the file was refused and not stored
    refused_reason: Mapped[str | None] = mapped_column(String(300))


class UtilityBill(Base):
    """A bill read out of an e-mail. It becomes an expense (app.billing.expenses) only when
    confirmed; the row keeps the link to the source file and the confidence of the reading."""
    __tablename__ = "utility_bills"

    building_id: Mapped[int] = _fk("buildings.id")
    message_id: Mapped[int | None] = _fk("mail_messages.id", nullable=True)
    attachment_id: Mapped[int | None] = _fk("mail_attachments.id", nullable=True)
    source_file_path: Mapped[str | None] = mapped_column(String(500))
    file_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    utility: Mapped[str] = mapped_column(String(20), default="other", index=True)
    supplier_name: Mapped[str | None] = mapped_column(String(200))
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    document_number: Mapped[str | None] = mapped_column(String(60))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    amount_agorot: Mapped[int | None] = mapped_column(Integer)            # including VAT
    amount_net_agorot: Mapped[int | None] = mapped_column(Integer)        # before VAT
    vat_agorot: Mapped[int | None] = mapped_column(Integer)
    due_date: Mapped[date | None] = mapped_column(Date)
    issue_date: Mapped[date | None] = mapped_column(Date)
    consumption_milli: Mapped[int | None] = mapped_column(Integer)        # thousandths of the unit
    consumption_unit: Mapped[str | None] = mapped_column(String(10))      # kwh | m3
    meter_number: Mapped[str | None] = mapped_column(String(60))
    contract_number: Mapped[str | None] = mapped_column(String(60))
    confidence: Mapped[int] = mapped_column(Integer, default=0)           # 0-100
    method: Mapped[str | None] = mapped_column(String(40))                # parser name | "llm" | "manual"
    issues_json: Mapped[list | None] = mapped_column(JSON)                # Hebrew sentences: why a person must look
    anomaly_json: Mapped[dict | None] = mapped_column(JSON)
    # pending_review | confirmed | rejected | duplicate
    status: Mapped[str] = mapped_column(String(20), default="pending_review", index=True)
    expense_id: Mapped[int | None] = _fk("expenses.id", nullable=True)
    confirmed_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class UtilityNotice(Base):
    """A notice from a supplier that is not a bill: abnormal consumption, a planned outage."""
    __tablename__ = "utility_notices"

    building_id: Mapped[int] = _fk("buildings.id")
    message_id: Mapped[int | None] = _fk("mail_messages.id", nullable=True)
    utility: Mapped[str] = mapped_column(String(20), default="other")
    notice_type: Mapped[str] = mapped_column(String(30))          # abnormal_consumption | planned_outage | other
    summary: Mapped[str | None] = mapped_column(Text)
    event_date: Mapped[date | None] = mapped_column(Date)
    ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open")       # open | handled


class WeatherSetting(Base):
    """A building's storm-preparation settings. No row = defaults (app.foresight.weather)."""
    __tablename__ = "weather_settings"

    building_id: Mapped[int] = mapped_column(ForeignKey("buildings.id"), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    areas_json: Mapped[list | None] = mapped_column(JSON)         # the owner's correction; None = from the city
    min_level: Mapped[str] = mapped_column(String(10), default="orange")
    notify_residents: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    tasks_json: Mapped[dict | None] = mapped_column(JSON)         # task key -> {"enabled": bool, "trade": str}


class WeatherWarning(Base):
    """One official warning as the feed carried it (not tied to a building)."""
    __tablename__ = "weather_warnings"

    external_id: Mapped[str] = mapped_column(String(100), unique=True)
    source: Mapped[str] = mapped_column(String(20), default="ims")
    hazard: Mapped[str] = mapped_column(String(20), index=True)
    level: Mapped[str] = mapped_column(String(10))
    advance: Mapped[bool] = mapped_column(Boolean, default=True)
    title: Mapped[str | None] = mapped_column(String(300))
    text: Mapped[str | None] = mapped_column(Text)
    areas_json: Mapped[list | None] = mapped_column(JSON)
    starts_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ends_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class WeatherRun(Base):
    """The preparation checklist ran for this building, hazard and day. Unique: once per warning."""
    __tablename__ = "weather_runs"
    __table_args__ = (UniqueConstraint("building_id", "hazard", "event_date"),)

    building_id: Mapped[int] = _fk("buildings.id")
    hazard: Mapped[str] = mapped_column(String(20))
    event_date: Mapped[date] = mapped_column(Date)
    level: Mapped[str] = mapped_column(String(10))
    warning_id: Mapped[int | None] = _fk("weather_warnings.id", nullable=True)
    ticket_ids_json: Mapped[list | None] = mapped_column(JSON)
    summary: Mapped[str | None] = mapped_column(Text)


class BuildingInspection(Base):
    """A periodic inspection of one building (catalogue: app.foresight.inspections.CATALOGUE).
    last_done_on is only ever a date a person entered; with no date the status is "unknown"."""
    __tablename__ = "building_inspections"
    __table_args__ = (UniqueConstraint("building_id", "type_key"),)

    building_id: Mapped[int] = _fk("buildings.id")
    type_key: Mapped[str] = mapped_column(String(40))
    applicable: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    interval_months: Mapped[int | None] = mapped_column(Integer)          # None = the catalogue's default
    vendor_id: Mapped[int | None] = _fk("vendors.id", nullable=True)
    recurring_task_id: Mapped[int | None] = _fk("recurring_tasks.id", nullable=True)
    last_done_on: Mapped[date | None] = mapped_column(Date)
    next_due: Mapped[date | None] = mapped_column(Date)
    certificate_file_path: Mapped[str | None] = mapped_column(String(500))
    awaiting_certificate_ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)
    notes: Mapped[str | None] = mapped_column(Text)


class InspectionRecord(Base):
    """History: every inspection date a person entered, with its certificate."""
    __tablename__ = "inspection_records"

    inspection_id: Mapped[int] = _fk("building_inspections.id")
    building_id: Mapped[int] = _fk("buildings.id")
    done_on: Mapped[date] = mapped_column(Date)
    certificate_file_path: Mapped[str | None] = mapped_column(String(500))
    ticket_id: Mapped[int | None] = _fk("tickets.id", nullable=True)
    recorded_by_person_id: Mapped[int | None] = _fk("persons.id", nullable=True)
    notes: Mapped[str | None] = mapped_column(Text)


def _coerce_enums_on_assignment() -> None:
    """Assigning a plain string to an enum column (unit.role = "owner") stores the enum
    member right away, so code can always rely on `.value` and on identity checks, and
    a wrong value fails at the assignment instead of at flush time."""
    for mapper in Base.registry.mappers:
        for attr in mapper.column_attrs:
            column_type = attr.columns[0].type
            enum_class = getattr(column_type, "enum_class", None)
            if enum_class is None:
                continue

            def coerce(target, value, oldvalue, initiator, _enum=enum_class):
                return value if value is None or isinstance(value, _enum) else _enum(value)

            event.listen(getattr(mapper.class_, attr.key), "set", coerce, retval=True)


_coerce_enums_on_assignment()

FINANCIAL_MODELS = [m.class_ for m in Base.registry.mappers if getattr(m.class_, "__audited__", False)]
