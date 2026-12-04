"""initial schema: all tables of plan 5.3 plus the additions in docs/changes.md

Revision ID: 0001
Revises: 
Create Date: 2026-12-03 13:23:03.633295
"""
import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # payments.receipt_id <-> receipts.payment_id reference each other. SQLite accepts a
    # forward reference inside CREATE TABLE (and cannot ALTER TABLE ADD CONSTRAINT);
    # PostgreSQL needs the constraint added after both tables exist.
    is_sqlite = op.get_bind().dialect.name == "sqlite"
    receipt_fk = ([sa.ForeignKeyConstraint(['receipt_id'], ['receipts.id'], name='fk_payments_receipt_id_receipts')]
                  if is_sqlite else [])
    op.create_table('audit_log',
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('actor', sa.String(length=60), nullable=False),
    sa.Column('action', sa.String(length=60), nullable=False),
    sa.Column('entity', sa.String(length=60), nullable=False),
    sa.Column('entity_id', sa.Integer(), nullable=True),
    sa.Column('before_json', sa.JSON(), nullable=True),
    sa.Column('after_json', sa.JSON(), nullable=True),
    sa.Column('ip', sa.String(length=60), nullable=True),
    sa.Column('building_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_log'))
    )
    with op.batch_alter_table('audit_log', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_audit_log_at'), ['at'], unique=False)
        batch_op.create_index(batch_op.f('ix_audit_log_building_id'), ['building_id'], unique=False)
        batch_op.create_index('ix_audit_log_entity', ['entity', 'entity_id'], unique=False)

    op.create_table('buildings',
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('address', sa.String(length=300), nullable=False),
    sa.Column('city', sa.String(length=100), nullable=False),
    sa.Column('gush', sa.String(length=20), nullable=True),
    sa.Column('helka', sa.String(length=20), nullable=True),
    sa.Column('units_count', sa.Integer(), nullable=False),
    sa.Column('has_elevator', sa.Boolean(), nullable=False),
    sa.Column('bylaws_type', sa.Enum('standard', 'agreed', name='bylawstype', native_enum=False, length=32), nullable=False),
    sa.Column('fee_method', sa.Enum('fixed', 'by_area', name='feemethod', native_enum=False, length=32), nullable=False),
    sa.Column('bank_name', sa.String(length=100), nullable=True),
    sa.Column('bank_branch', sa.String(length=20), nullable=True),
    sa.Column('bank_account', sa.String(length=40), nullable=True),
    sa.Column('payment_provider_account_ref', sa.String(length=200), nullable=True),
    sa.Column('instant_limit_agorot', sa.Integer(), nullable=False),
    sa.Column('quotes_limit_agorot', sa.Integer(), nullable=False),
    sa.Column('emergency_limit_agorot', sa.Integer(), nullable=False),
    sa.Column('late_interest_basis', sa.Text(), nullable=True),
    sa.Column('main_water_valve_note', sa.Text(), nullable=True),
    sa.Column('emergency_numbers_json', sa.JSON(), nullable=True),
    sa.Column('status', sa.Enum('lead', 'onboarding', 'active', 'offboarding', 'closed', name='buildingstatus', native_enum=False, length=32), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('free_until', sa.Date(), nullable=True),
    sa.Column('fee_per_unit_agorot', sa.Integer(), nullable=False),
    sa.Column('min_fee_agorot', sa.Integer(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_buildings'))
    )
    with op.batch_alter_table('buildings', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_buildings_status'), ['status'], unique=False)

    op.create_table('jobs',
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('run_key', sa.String(length=200), nullable=False),
    sa.Column('status', sa.Enum('running', 'done', 'failed', name='jobstatus', native_enum=False, length=32), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_jobs')),
    sa.UniqueConstraint('run_key', name=op.f('uq_jobs_run_key'))
    )
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_jobs_name'), ['name'], unique=False)

    op.create_table('leads',
    sa.Column('contact_name', sa.String(length=200), nullable=False),
    sa.Column('phone', sa.String(length=30), nullable=True),
    sa.Column('address', sa.String(length=300), nullable=True),
    sa.Column('units_count', sa.Integer(), nullable=True),
    sa.Column('current_manager', sa.String(length=200), nullable=True),
    sa.Column('current_fee_agorot', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('source', sa.String(length=60), nullable=True),
    sa.Column('quote_pdf_path', sa.String(length=500), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_leads'))
    )
    op.create_table('persons',
    sa.Column('full_name', sa.String(length=200), nullable=False),
    sa.Column('phone_e164', sa.String(length=20), nullable=True),
    sa.Column('email', sa.String(length=200), nullable=True),
    sa.Column('language', sa.String(length=8), nullable=False),
    sa.Column('whatsapp_opt_in_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('comms_level', sa.Enum('all', 'essential_only', name='commslevel', native_enum=False, length=32), nullable=False),
    sa.Column('verified', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_persons')),
    sa.UniqueConstraint('phone_e164', name=op.f('uq_persons_phone_e164'))
    )
    op.create_table('vendors',
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('trade', sa.Enum('cleaning', 'gardening', 'elevator', 'plumbing', 'electric', 'locksmith', 'other', name='trade', native_enum=False, length=32), nullable=False),
    sa.Column('phone_e164', sa.String(length=20), nullable=True),
    sa.Column('license_number', sa.String(length=60), nullable=True),
    sa.Column('license_expiry', sa.Date(), nullable=True),
    sa.Column('insurance_expiry', sa.Date(), nullable=True),
    sa.Column('price_list_json', sa.JSON(), nullable=True),
    sa.Column('night_callout_agorot', sa.Integer(), nullable=True),
    sa.Column('rating', sa.Numeric(precision=3, scale=2, asdecimal=False), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('available_shabbat_holidays', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_vendors'))
    )
    with op.batch_alter_table('vendors', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_vendors_phone_e164'), ['phone_e164'], unique=False)
        batch_op.create_index(batch_op.f('ix_vendors_trade'), ['trade'], unique=False)

    op.create_table('assembly_resolutions',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('held_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('subject', sa.String(length=300), nullable=False),
    sa.Column('votes_for_units_json', sa.JSON(), nullable=True),
    sa.Column('share_for_pct', sa.Numeric(precision=6, scale=2, asdecimal=False), nullable=True),
    sa.Column('required_pct', sa.Numeric(precision=6, scale=2, asdecimal=False), nullable=False),
    sa.Column('passed', sa.Boolean(), nullable=True),
    sa.Column('protocol_file_path', sa.String(length=500), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_assembly_resolutions_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_assembly_resolutions'))
    )
    with op.batch_alter_table('assembly_resolutions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_assembly_resolutions_building_id'), ['building_id'], unique=False)

    op.create_table('building_vendors',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('vendor_id', sa.Integer(), nullable=False),
    sa.Column('trade', sa.Enum('cleaning', 'gardening', 'elevator', 'plumbing', 'electric', 'locksmith', 'other', name='trade', native_enum=False, length=32), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('is_on_call', sa.Boolean(), nullable=False),
    sa.Column('on_call_priority', sa.Integer(), nullable=True),
    sa.Column('contract_file_path', sa.String(length=500), nullable=True),
    sa.Column('contract_monthly_agorot', sa.Integer(), nullable=True),
    sa.Column('contract_end_date', sa.Date(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_building_vendors_building_id_buildings')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_building_vendors_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_building_vendors'))
    )
    with op.batch_alter_table('building_vendors', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_building_vendors_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_building_vendors_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('committee_members',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.Enum('chair', 'treasurer', 'member', name='committeerole', native_enum=False, length=32), nullable=False),
    sa.Column('can_approve', sa.Boolean(), nullable=False),
    sa.Column('is_bank_signatory', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_committee_members_building_id_buildings')),
    sa.ForeignKeyConstraint(['person_id'], ['persons.id'], name=op.f('fk_committee_members_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_committee_members')),
    sa.UniqueConstraint('building_id', 'person_id', name=op.f('uq_committee_members_building_id'))
    )
    with op.batch_alter_table('committee_members', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_committee_members_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_committee_members_person_id'), ['person_id'], unique=False)

    op.create_table('company_invoices',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('period', sa.String(length=7), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('vat_agorot', sa.Integer(), nullable=False),
    sa.Column('provider_doc_id', sa.String(length=100), nullable=True),
    sa.Column('pdf_path', sa.String(length=500), nullable=True),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_company_invoices_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_company_invoices')),
    sa.UniqueConstraint('building_id', 'period', name=op.f('uq_company_invoices_building_id'))
    )
    with op.batch_alter_table('company_invoices', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_company_invoices_building_id'), ['building_id'], unique=False)

    op.create_table('conversations',
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('phone_e164', sa.String(length=20), nullable=True),
    sa.Column('building_id', sa.Integer(), nullable=True),
    sa.Column('counterpart_type', sa.Enum('resident', 'vendor', 'committee', name='counterparttype', native_enum=False, length=32), nullable=False),
    sa.Column('state_json', sa.JSON(), nullable=True),
    sa.Column('last_inbound_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('handoff_status', sa.Enum('none', 'pending', 'taken', name='handoffstatus', native_enum=False, length=32), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_conversations_building_id_buildings')),
    sa.ForeignKeyConstraint(['person_id'], ['persons.id'], name=op.f('fk_conversations_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_conversations'))
    )
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_conversations_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_conversations_handoff_status'), ['handoff_status'], unique=False)
        batch_op.create_index(batch_op.f('ix_conversations_person_id'), ['person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_conversations_phone_e164'), ['phone_e164'], unique=False)

    op.create_table('monthly_reports',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('period', sa.String(length=7), nullable=False),
    sa.Column('status', sa.Enum('draft', 'blocked', 'reviewed', 'sent', name='reportstatus', native_enum=False, length=32), nullable=False),
    sa.Column('committee_pdf_path', sa.String(length=500), nullable=True),
    sa.Column('residents_pdf_path', sa.String(length=500), nullable=True),
    sa.Column('totals_json', sa.JSON(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_monthly_reports_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_monthly_reports')),
    sa.UniqueConstraint('building_id', 'period', name=op.f('uq_monthly_reports_building_id'))
    )
    with op.batch_alter_table('monthly_reports', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_monthly_reports_building_id'), ['building_id'], unique=False)

    op.create_table('outbox',
    sa.Column('to_phone', sa.String(length=20), nullable=False),
    sa.Column('kind', sa.Enum('text', 'template', 'document', name='outboxkind', native_enum=False, length=32), nullable=False),
    sa.Column('payload_json', sa.JSON(), nullable=False),
    sa.Column('status', sa.Enum('queued', 'sent', 'failed', name='outboxstatus', native_enum=False, length=32), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('building_id', sa.Integer(), nullable=True),
    sa.Column('priority', sa.Enum('normal', 'emergency', name='outboxpriority', native_enum=False, length=32), nullable=False),
    sa.Column('proactive', sa.Boolean(), nullable=False),
    sa.Column('not_before', sa.DateTime(timezone=True), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('provider_message_id', sa.String(length=200), nullable=True),
    sa.Column('delivery_status', sa.String(length=20), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_outbox_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_outbox'))
    )
    with op.batch_alter_table('outbox', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_outbox_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_outbox_provider_message_id'), ['provider_message_id'], unique=False)
        batch_op.create_index('ix_outbox_status_not_before', ['status', 'not_before'], unique=False)
        batch_op.create_index(batch_op.f('ix_outbox_to_phone'), ['to_phone'], unique=False)

    op.create_table('payment_batches',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('total_agorot', sa.Integer(), nullable=False),
    sa.Column('status', sa.Enum('sent_to_committee', 'executed', name='paymentbatchstatus', native_enum=False, length=32), nullable=False),
    sa.Column('items_json', sa.JSON(), nullable=True),
    sa.Column('executed_by_person_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_payment_batches_building_id_buildings')),
    sa.ForeignKeyConstraint(['executed_by_person_id'], ['persons.id'], name=op.f('fk_payment_batches_executed_by_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_batches'))
    )
    with op.batch_alter_table('payment_batches', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_payment_batches_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_payment_batches_executed_by_person_id'), ['executed_by_person_id'], unique=False)

    op.create_table('tickets',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('reporter_person_id', sa.Integer(), nullable=True),
    sa.Column('category', sa.String(length=40), nullable=False),
    sa.Column('urgency', sa.Enum('normal', 'urgent', 'emergency', name='ticketurgency', native_enum=False, length=32), nullable=False),
    sa.Column('location', sa.String(length=300), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('status', sa.Enum('new', 'triaged', 'awaiting_quotes', 'awaiting_approval', 'assigned', 'scheduled', 'in_progress', 'done_by_vendor', 'verified', 'closed', 'cancelled', 'escalated', name='ticketstatus', native_enum=False, length=32), nullable=False),
    sa.Column('assigned_vendor_id', sa.Integer(), nullable=True),
    sa.Column('estimated_agorot', sa.Integer(), nullable=True),
    sa.Column('approved_agorot', sa.Integer(), nullable=True),
    sa.Column('approved_by_person_id', sa.Integer(), nullable=True),
    sa.Column('scheduled_for', sa.DateTime(timezone=True), nullable=True),
    sa.Column('opened_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('reopened_count', sa.Integer(), nullable=False),
    sa.Column('parent_ticket_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approved_by_person_id'], ['persons.id'], name=op.f('fk_tickets_approved_by_person_id_persons')),
    sa.ForeignKeyConstraint(['assigned_vendor_id'], ['vendors.id'], name=op.f('fk_tickets_assigned_vendor_id_vendors')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_tickets_building_id_buildings')),
    sa.ForeignKeyConstraint(['parent_ticket_id'], ['tickets.id'], name=op.f('fk_tickets_parent_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['reporter_person_id'], ['persons.id'], name=op.f('fk_tickets_reporter_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_tickets'))
    )
    with op.batch_alter_table('tickets', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_tickets_approved_by_person_id'), ['approved_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_tickets_assigned_vendor_id'), ['assigned_vendor_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_tickets_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_tickets_parent_ticket_id'), ['parent_ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_tickets_reporter_person_id'), ['reporter_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_tickets_status'), ['status'], unique=False)

    op.create_table('units',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('floor', sa.Integer(), nullable=True),
    sa.Column('area_sqm', sa.Numeric(precision=8, scale=2, asdecimal=False), nullable=True),
    sa.Column('monthly_fee_agorot', sa.Integer(), nullable=False),
    sa.Column('opening_balance_agorot', sa.Integer(), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_units_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_units')),
    sa.UniqueConstraint('building_id', 'number', name=op.f('uq_units_building_id'))
    )
    with op.batch_alter_table('units', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_units_building_id'), ['building_id'], unique=False)

    op.create_table('users',
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.Enum('admin', 'committee', 'owner_viewer', name='userrole', native_enum=False, length=32), nullable=False),
    sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('otp_hash', sa.String(length=128), nullable=True),
    sa.Column('otp_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('otp_attempts', sa.Integer(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['person_id'], ['persons.id'], name=op.f('fk_users_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users')),
    sa.UniqueConstraint('person_id', name=op.f('uq_users_person_id'))
    )
    op.create_table('agreements',
    sa.Column('building_id', sa.Integer(), nullable=True),
    sa.Column('type', sa.Enum('management', 'privacy_notice_version', 'vendor_terms', name='agreementtype', native_enum=False, length=32), nullable=False),
    sa.Column('version', sa.String(length=40), nullable=False),
    sa.Column('signed_by_person_id', sa.Integer(), nullable=True),
    sa.Column('signed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('file_path', sa.String(length=500), nullable=True),
    sa.Column('assembly_resolution_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['assembly_resolution_id'], ['assembly_resolutions.id'], name=op.f('fk_agreements_assembly_resolution_id_assembly_resolutions')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_agreements_building_id_buildings')),
    sa.ForeignKeyConstraint(['signed_by_person_id'], ['persons.id'], name=op.f('fk_agreements_signed_by_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agreements'))
    )
    with op.batch_alter_table('agreements', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_agreements_assembly_resolution_id'), ['assembly_resolution_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_agreements_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_agreements_signed_by_person_id'), ['signed_by_person_id'], unique=False)

    op.create_table('charges',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('unit_id', sa.Integer(), nullable=False),
    sa.Column('period', sa.String(length=7), nullable=False),
    sa.Column('type', sa.Enum('monthly', 'special', 'opening_balance', 'interest', name='chargetype', native_enum=False, length=32), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('due_date', sa.Date(), nullable=True),
    sa.Column('status', sa.Enum('open', 'partial', 'paid', 'cancelled', name='chargestatus', native_enum=False, length=32), nullable=False),
    sa.Column('description', sa.String(length=300), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_charges_building_id_buildings')),
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_charges_unit_id_units')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_charges'))
    )
    with op.batch_alter_table('charges', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_charges_building_id'), ['building_id'], unique=False)
        batch_op.create_index('ix_charges_building_unit_period', ['building_id', 'unit_id', 'period'], unique=False)
        batch_op.create_index(batch_op.f('ix_charges_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_charges_unit_id'), ['unit_id'], unique=False)

    op.create_table('debt_cases',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('unit_id', sa.Integer(), nullable=False),
    sa.Column('opened_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('stage', sa.Enum('reminder1', 'reminder2', 'notice', 'personal', 'warning_letter', 'claim_ready', 'closed', name='debtstage', native_enum=False, length=32), nullable=False),
    sa.Column('stage_due_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('total_agorot', sa.Integer(), nullable=False),
    sa.Column('frozen_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_reason', sa.String(length=200), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_debt_cases_building_id_buildings')),
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_debt_cases_unit_id_units')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_debt_cases'))
    )
    with op.batch_alter_table('debt_cases', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_debt_cases_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_debt_cases_stage'), ['stage'], unique=False)
        batch_op.create_index(batch_op.f('ix_debt_cases_unit_id'), ['unit_id'], unique=False)

    op.create_table('emergency_dispatches',
    sa.Column('ticket_id', sa.Integer(), nullable=False),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('attempt_no', sa.Integer(), nullable=False),
    sa.Column('channel', sa.Enum('whatsapp', 'voice', name='dispatchchannel', native_enum=False, length=32), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('result', sa.Enum('accepted', 'no_answer', 'declined', name='dispatchresult', native_enum=False, length=32), nullable=True),
    sa.Column('escalated_to', sa.String(length=100), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_emergency_dispatches_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_emergency_dispatches_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_emergency_dispatches'))
    )
    with op.batch_alter_table('emergency_dispatches', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_emergency_dispatches_ticket_id'), ['ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_emergency_dispatches_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('expenses',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('category', sa.String(length=60), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('vat_included', sa.Boolean(), nullable=False),
    sa.Column('invoice_number', sa.String(length=60), nullable=True),
    sa.Column('invoice_file_path', sa.String(length=500), nullable=True),
    sa.Column('invoice_date', sa.Date(), nullable=True),
    sa.Column('status', sa.Enum('pending_approval', 'approved', 'in_payment_batch', 'paid', name='expensestatus', native_enum=False, length=32), nullable=False),
    sa.Column('approved_by_person_id', sa.Integer(), nullable=True),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approved_by_person_id'], ['persons.id'], name=op.f('fk_expenses_approved_by_person_id_persons')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_expenses_building_id_buildings')),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_expenses_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_expenses_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_expenses'))
    )
    with op.batch_alter_table('expenses', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_expenses_approved_by_person_id'), ['approved_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_expenses_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_expenses_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_expenses_ticket_id'), ['ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_expenses_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('messages',
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('direction', sa.Enum('in', 'out', name='messagedirection', native_enum=False, length=32), nullable=False),
    sa.Column('body', sa.Text(), nullable=True),
    sa.Column('media_path', sa.String(length=500), nullable=True),
    sa.Column('template_name', sa.String(length=100), nullable=True),
    sa.Column('provider_message_id', sa.String(length=200), nullable=True),
    sa.Column('llm_tool_calls_json', sa.JSON(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('delivery_status', sa.String(length=20), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], name=op.f('fk_messages_conversation_id_conversations')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_messages')),
    sa.UniqueConstraint('provider_message_id', name=op.f('uq_messages_provider_message_id'))
    )
    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_messages_conversation_id'), ['conversation_id'], unique=False)

    op.create_table('payments',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('unit_id', sa.Integer(), nullable=True),
    sa.Column('payer_person_id', sa.Integer(), nullable=True),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('fee_agorot', sa.Integer(), nullable=False),
    sa.Column('method', sa.Enum('card', 'bit', 'bank_transfer', 'cash_reported', 'cheque', name='paymentmethod', native_enum=False, length=32), nullable=False),
    sa.Column('provider_payment_id', sa.String(length=100), nullable=True),
    sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('source', sa.Enum('webhook', 'bank_match', 'manual', name='paymentsource', native_enum=False, length=32), nullable=False),
    sa.Column('receipt_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_payments_building_id_buildings')),
    sa.ForeignKeyConstraint(['payer_person_id'], ['persons.id'], name=op.f('fk_payments_payer_person_id_persons')),
    *receipt_fk,
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_payments_unit_id_units')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payments')),
    sa.UniqueConstraint('provider_payment_id', name=op.f('uq_payments_provider_payment_id'))
    )
    with op.batch_alter_table('payments', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_payments_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_payments_payer_person_id'), ['payer_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_payments_unit_id'), ['unit_id'], unique=False)

    op.create_table('recurring_mandates',
    sa.Column('unit_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('provider_token', sa.String(length=200), nullable=False),
    sa.Column('status', sa.Enum('active', 'failed', 'cancelled', name='mandatestatus', native_enum=False, length=32), nullable=False),
    sa.Column('last_charged_period', sa.String(length=7), nullable=True),
    sa.Column('fail_count', sa.Integer(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['person_id'], ['persons.id'], name=op.f('fk_recurring_mandates_person_id_persons')),
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_recurring_mandates_unit_id_units')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_recurring_mandates'))
    )
    with op.batch_alter_table('recurring_mandates', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_recurring_mandates_person_id'), ['person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recurring_mandates_unit_id'), ['unit_id'], unique=False)

    op.create_table('recurring_tasks',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('trade', sa.Enum('cleaning', 'gardening', 'elevator', 'plumbing', 'electric', 'locksmith', 'other', name='trade', native_enum=False, length=32), nullable=True),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('rrule', sa.String(length=200), nullable=False),
    sa.Column('next_due', sa.Date(), nullable=True),
    sa.Column('last_done_ticket_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_recurring_tasks_building_id_buildings')),
    sa.ForeignKeyConstraint(['last_done_ticket_id'], ['tickets.id'], name=op.f('fk_recurring_tasks_last_done_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_recurring_tasks_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_recurring_tasks'))
    )
    with op.batch_alter_table('recurring_tasks', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_recurring_tasks_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recurring_tasks_last_done_ticket_id'), ['last_done_ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recurring_tasks_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('ticket_events',
    sa.Column('ticket_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('actor', sa.String(length=60), nullable=False),
    sa.Column('type', sa.String(length=60), nullable=False),
    sa.Column('data_json', sa.JSON(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_ticket_events_ticket_id_tickets')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_ticket_events'))
    )
    with op.batch_alter_table('ticket_events', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_ticket_events_ticket_id'), ['ticket_id'], unique=False)

    op.create_table('unit_persons',
    sa.Column('unit_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.Enum('owner', 'tenant', name='unitrole', native_enum=False, length=32), nullable=False),
    sa.Column('is_payer', sa.Boolean(), nullable=False),
    sa.Column('from_date', sa.Date(), nullable=True),
    sa.Column('to_date', sa.Date(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['person_id'], ['persons.id'], name=op.f('fk_unit_persons_person_id_persons')),
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_unit_persons_unit_id_units')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_unit_persons'))
    )
    with op.batch_alter_table('unit_persons', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_unit_persons_person_id'), ['person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_unit_persons_unit_id'), ['unit_id'], unique=False)

    op.create_table('bank_transactions',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('value_date', sa.Date(), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=True),
    sa.Column('reference', sa.String(length=100), nullable=True),
    sa.Column('balance_after_agorot', sa.Integer(), nullable=True),
    sa.Column('import_batch_id', sa.String(length=64), nullable=True),
    sa.Column('match_status', sa.Enum('unmatched', 'auto', 'manual', 'ignored', name='bankmatchstatus', native_enum=False, length=32), nullable=False),
    sa.Column('matched_payment_id', sa.Integer(), nullable=True),
    sa.Column('matched_expense_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_bank_transactions_building_id_buildings')),
    sa.ForeignKeyConstraint(['matched_expense_id'], ['expenses.id'], name=op.f('fk_bank_transactions_matched_expense_id_expenses')),
    sa.ForeignKeyConstraint(['matched_payment_id'], ['payments.id'], name=op.f('fk_bank_transactions_matched_payment_id_payments')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bank_transactions'))
    )
    with op.batch_alter_table('bank_transactions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_bank_transactions_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_bank_transactions_import_batch_id'), ['import_batch_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_bank_transactions_match_status'), ['match_status'], unique=False)
        batch_op.create_index(batch_op.f('ix_bank_transactions_matched_expense_id'), ['matched_expense_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_bank_transactions_matched_payment_id'), ['matched_payment_id'], unique=False)

    op.create_table('debt_actions',
    sa.Column('debt_case_id', sa.Integer(), nullable=False),
    sa.Column('stage', sa.Enum('reminder1', 'reminder2', 'notice', 'personal', 'warning_letter', 'claim_ready', 'closed', name='debtstage', native_enum=False, length=32), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('document_file_path', sa.String(length=500), nullable=True),
    sa.Column('approved_by_person_id', sa.Integer(), nullable=True),
    sa.Column('delivery_proof', sa.String(length=500), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approved_by_person_id'], ['persons.id'], name=op.f('fk_debt_actions_approved_by_person_id_persons')),
    sa.ForeignKeyConstraint(['debt_case_id'], ['debt_cases.id'], name=op.f('fk_debt_actions_debt_case_id_debt_cases')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_debt_actions'))
    )
    with op.batch_alter_table('debt_actions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_debt_actions_approved_by_person_id'), ['approved_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_debt_actions_debt_case_id'), ['debt_case_id'], unique=False)

    op.create_table('documents',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('unit_id', sa.Integer(), nullable=True),
    sa.Column('debt_case_id', sa.Integer(), nullable=True),
    sa.Column('doc_type', sa.Enum('fee_resolution', 'committee_appointment', 'agreed_bylaws', 'land_registry_extract', 'delivery_proof', 'other', name='documenttype', native_enum=False, length=32), nullable=False),
    sa.Column('title', sa.String(length=300), nullable=True),
    sa.Column('file_path', sa.String(length=500), nullable=False),
    sa.Column('original_filename', sa.String(length=300), nullable=True),
    sa.Column('content_type', sa.String(length=100), nullable=True),
    sa.Column('size_bytes', sa.Integer(), nullable=True),
    sa.Column('uploaded_by_person_id', sa.Integer(), nullable=True),
    sa.Column('uploaded_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_documents_building_id_buildings')),
    sa.ForeignKeyConstraint(['debt_case_id'], ['debt_cases.id'], name=op.f('fk_documents_debt_case_id_debt_cases')),
    sa.ForeignKeyConstraint(['unit_id'], ['units.id'], name=op.f('fk_documents_unit_id_units')),
    sa.ForeignKeyConstraint(['uploaded_by_person_id'], ['persons.id'], name=op.f('fk_documents_uploaded_by_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_documents'))
    )
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_documents_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_documents_debt_case_id'), ['debt_case_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_documents_doc_type'), ['doc_type'], unique=False)
        batch_op.create_index(batch_op.f('ix_documents_unit_id'), ['unit_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_documents_uploaded_by_person_id'), ['uploaded_by_person_id'], unique=False)

    op.create_table('payment_allocations',
    sa.Column('payment_id', sa.Integer(), nullable=False),
    sa.Column('charge_id', sa.Integer(), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['charge_id'], ['charges.id'], name=op.f('fk_payment_allocations_charge_id_charges')),
    sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], name=op.f('fk_payment_allocations_payment_id_payments')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_allocations'))
    )
    with op.batch_alter_table('payment_allocations', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_payment_allocations_charge_id'), ['charge_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_payment_allocations_payment_id'), ['payment_id'], unique=False)

    op.create_table('payment_plans',
    sa.Column('debt_case_id', sa.Integer(), nullable=False),
    sa.Column('installments_json', sa.JSON(), nullable=False),
    sa.Column('approved_by_person_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approved_by_person_id'], ['persons.id'], name=op.f('fk_payment_plans_approved_by_person_id_persons')),
    sa.ForeignKeyConstraint(['debt_case_id'], ['debt_cases.id'], name=op.f('fk_payment_plans_debt_case_id_debt_cases')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_plans'))
    )
    with op.batch_alter_table('payment_plans', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_payment_plans_approved_by_person_id'), ['approved_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_payment_plans_debt_case_id'), ['debt_case_id'], unique=False)

    op.create_table('quotes',
    sa.Column('ticket_id', sa.Integer(), nullable=False),
    sa.Column('vendor_id', sa.Integer(), nullable=False),
    sa.Column('amount_agorot', sa.Integer(), nullable=True),
    sa.Column('includes_vat', sa.Boolean(), nullable=True),
    sa.Column('eta_date', sa.Date(), nullable=True),
    sa.Column('warranty_text', sa.String(length=300), nullable=True),
    sa.Column('raw_message_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.Enum('requested', 'received', 'no_response', 'chosen', 'rejected', name='quotestatus', native_enum=False, length=32), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['raw_message_id'], ['messages.id'], name=op.f('fk_quotes_raw_message_id_messages')),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_quotes_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_quotes_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_quotes'))
    )
    with op.batch_alter_table('quotes', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_quotes_raw_message_id'), ['raw_message_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_quotes_ticket_id'), ['ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_quotes_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('receipts',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('payment_id', sa.Integer(), nullable=False),
    sa.Column('file_path', sa.String(length=500), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_receipts_building_id_buildings')),
    sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], name=op.f('fk_receipts_payment_id_payments')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_receipts')),
    sa.UniqueConstraint('building_id', 'number', name=op.f('uq_receipts_building_id'))
    )
    with op.batch_alter_table('receipts', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_receipts_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_receipts_payment_id'), ['payment_id'], unique=False)
    if not is_sqlite:
        op.create_foreign_key('fk_payments_receipt_id_receipts', 'payments', 'receipts', ['receipt_id'], ['id'])


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint('fk_payments_receipt_id_receipts', 'payments', type_='foreignkey')
    with op.batch_alter_table('receipts', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_receipts_payment_id'))
        batch_op.drop_index(batch_op.f('ix_receipts_building_id'))

    op.drop_table('receipts')
    with op.batch_alter_table('quotes', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_quotes_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_quotes_ticket_id'))
        batch_op.drop_index(batch_op.f('ix_quotes_raw_message_id'))

    op.drop_table('quotes')
    with op.batch_alter_table('payment_plans', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_payment_plans_debt_case_id'))
        batch_op.drop_index(batch_op.f('ix_payment_plans_approved_by_person_id'))

    op.drop_table('payment_plans')
    with op.batch_alter_table('payment_allocations', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_payment_allocations_payment_id'))
        batch_op.drop_index(batch_op.f('ix_payment_allocations_charge_id'))

    op.drop_table('payment_allocations')
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_documents_uploaded_by_person_id'))
        batch_op.drop_index(batch_op.f('ix_documents_unit_id'))
        batch_op.drop_index(batch_op.f('ix_documents_doc_type'))
        batch_op.drop_index(batch_op.f('ix_documents_debt_case_id'))
        batch_op.drop_index(batch_op.f('ix_documents_building_id'))

    op.drop_table('documents')
    with op.batch_alter_table('debt_actions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_debt_actions_debt_case_id'))
        batch_op.drop_index(batch_op.f('ix_debt_actions_approved_by_person_id'))

    op.drop_table('debt_actions')
    with op.batch_alter_table('bank_transactions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_bank_transactions_matched_payment_id'))
        batch_op.drop_index(batch_op.f('ix_bank_transactions_matched_expense_id'))
        batch_op.drop_index(batch_op.f('ix_bank_transactions_match_status'))
        batch_op.drop_index(batch_op.f('ix_bank_transactions_import_batch_id'))
        batch_op.drop_index(batch_op.f('ix_bank_transactions_building_id'))

    op.drop_table('bank_transactions')
    with op.batch_alter_table('unit_persons', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_unit_persons_unit_id'))
        batch_op.drop_index(batch_op.f('ix_unit_persons_person_id'))

    op.drop_table('unit_persons')
    with op.batch_alter_table('ticket_events', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_ticket_events_ticket_id'))

    op.drop_table('ticket_events')
    with op.batch_alter_table('recurring_tasks', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_recurring_tasks_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_recurring_tasks_last_done_ticket_id'))
        batch_op.drop_index(batch_op.f('ix_recurring_tasks_building_id'))

    op.drop_table('recurring_tasks')
    with op.batch_alter_table('recurring_mandates', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_recurring_mandates_unit_id'))
        batch_op.drop_index(batch_op.f('ix_recurring_mandates_person_id'))

    op.drop_table('recurring_mandates')
    with op.batch_alter_table('payments', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_payments_unit_id'))
        batch_op.drop_index(batch_op.f('ix_payments_payer_person_id'))
        batch_op.drop_index(batch_op.f('ix_payments_building_id'))

    op.drop_table('payments')
    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_messages_conversation_id'))

    op.drop_table('messages')
    with op.batch_alter_table('expenses', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_expenses_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_expenses_ticket_id'))
        batch_op.drop_index(batch_op.f('ix_expenses_status'))
        batch_op.drop_index(batch_op.f('ix_expenses_building_id'))
        batch_op.drop_index(batch_op.f('ix_expenses_approved_by_person_id'))

    op.drop_table('expenses')
    with op.batch_alter_table('emergency_dispatches', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_emergency_dispatches_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_emergency_dispatches_ticket_id'))

    op.drop_table('emergency_dispatches')
    with op.batch_alter_table('debt_cases', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_debt_cases_unit_id'))
        batch_op.drop_index(batch_op.f('ix_debt_cases_stage'))
        batch_op.drop_index(batch_op.f('ix_debt_cases_building_id'))

    op.drop_table('debt_cases')
    with op.batch_alter_table('charges', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_charges_unit_id'))
        batch_op.drop_index(batch_op.f('ix_charges_status'))
        batch_op.drop_index('ix_charges_building_unit_period')
        batch_op.drop_index(batch_op.f('ix_charges_building_id'))

    op.drop_table('charges')
    with op.batch_alter_table('agreements', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_agreements_signed_by_person_id'))
        batch_op.drop_index(batch_op.f('ix_agreements_building_id'))
        batch_op.drop_index(batch_op.f('ix_agreements_assembly_resolution_id'))

    op.drop_table('agreements')
    op.drop_table('users')
    with op.batch_alter_table('units', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_units_building_id'))

    op.drop_table('units')
    with op.batch_alter_table('tickets', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_tickets_status'))
        batch_op.drop_index(batch_op.f('ix_tickets_reporter_person_id'))
        batch_op.drop_index(batch_op.f('ix_tickets_parent_ticket_id'))
        batch_op.drop_index(batch_op.f('ix_tickets_building_id'))
        batch_op.drop_index(batch_op.f('ix_tickets_assigned_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_tickets_approved_by_person_id'))

    op.drop_table('tickets')
    with op.batch_alter_table('payment_batches', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_payment_batches_executed_by_person_id'))
        batch_op.drop_index(batch_op.f('ix_payment_batches_building_id'))

    op.drop_table('payment_batches')
    with op.batch_alter_table('outbox', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_outbox_to_phone'))
        batch_op.drop_index('ix_outbox_status_not_before')
        batch_op.drop_index(batch_op.f('ix_outbox_provider_message_id'))
        batch_op.drop_index(batch_op.f('ix_outbox_building_id'))

    op.drop_table('outbox')
    with op.batch_alter_table('monthly_reports', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_monthly_reports_building_id'))

    op.drop_table('monthly_reports')
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_conversations_phone_e164'))
        batch_op.drop_index(batch_op.f('ix_conversations_person_id'))
        batch_op.drop_index(batch_op.f('ix_conversations_handoff_status'))
        batch_op.drop_index(batch_op.f('ix_conversations_building_id'))

    op.drop_table('conversations')
    with op.batch_alter_table('company_invoices', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_company_invoices_building_id'))

    op.drop_table('company_invoices')
    with op.batch_alter_table('committee_members', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_committee_members_person_id'))
        batch_op.drop_index(batch_op.f('ix_committee_members_building_id'))

    op.drop_table('committee_members')
    with op.batch_alter_table('building_vendors', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_building_vendors_vendor_id'))
        batch_op.drop_index(batch_op.f('ix_building_vendors_building_id'))

    op.drop_table('building_vendors')
    with op.batch_alter_table('assembly_resolutions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_assembly_resolutions_building_id'))

    op.drop_table('assembly_resolutions')
    with op.batch_alter_table('vendors', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_vendors_trade'))
        batch_op.drop_index(batch_op.f('ix_vendors_phone_e164'))

    op.drop_table('vendors')
    op.drop_table('persons')
    op.drop_table('leads')
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_jobs_name'))

    op.drop_table('jobs')
    with op.batch_alter_table('buildings', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_buildings_status'))

    op.drop_table('buildings')
    with op.batch_alter_table('audit_log', schema=None) as batch_op:
        batch_op.drop_index('ix_audit_log_entity')
        batch_op.drop_index(batch_op.f('ix_audit_log_building_id'))
        batch_op.drop_index(batch_op.f('ix_audit_log_at'))

    op.drop_table('audit_log')
