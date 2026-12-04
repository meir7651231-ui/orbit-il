"""package 10, feature 1: a building's inbound e-mail address, approved senders, received messages
and their files, the bills and notices read out of them

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04 18:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('mail_addresses',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_mail_addresses_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_mail_addresses')),
    sa.UniqueConstraint('building_id', name=op.f('uq_mail_addresses_building_id')),
    sa.UniqueConstraint('token', name=op.f('uq_mail_addresses_token'))
    )

    op.create_table('mail_messages',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('provider_message_id', sa.String(length=300), nullable=False),
    sa.Column('recipient', sa.String(length=300), nullable=False),
    sa.Column('envelope_sender', sa.String(length=300), nullable=True),
    sa.Column('from_address', sa.String(length=300), nullable=True),
    sa.Column('from_name', sa.String(length=300), nullable=True),
    sa.Column('subject', sa.String(length=500), nullable=True),
    sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('original_file_path', sa.String(length=500), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('auth_json', sa.JSON(), nullable=True),
    sa.Column('decided_by_person_id', sa.Integer(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_mail_messages_building_id_buildings')),
    sa.ForeignKeyConstraint(['decided_by_person_id'], ['persons.id'], name=op.f('fk_mail_messages_decided_by_person_id_persons')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_mail_messages')),
    sa.UniqueConstraint('building_id', 'provider_message_id', name=op.f('uq_mail_messages_building_id'))
    )
    with op.batch_alter_table('mail_messages') as batch_op:
        batch_op.create_index(batch_op.f('ix_mail_messages_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_messages_decided_by_person_id'), ['decided_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_messages_status'), ['status'], unique=False)

    op.create_table('mail_senders',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('pattern', sa.String(length=200), nullable=False),
    sa.Column('label', sa.String(length=200), nullable=True),
    sa.Column('utility', sa.String(length=20), nullable=True),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('approved_by_person_id', sa.Integer(), nullable=True),
    sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approved_by_person_id'], ['persons.id'], name=op.f('fk_mail_senders_approved_by_person_id_persons')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_mail_senders_building_id_buildings')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_mail_senders_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_mail_senders')),
    sa.UniqueConstraint('building_id', 'pattern', name=op.f('uq_mail_senders_building_id'))
    )
    with op.batch_alter_table('mail_senders') as batch_op:
        batch_op.create_index(batch_op.f('ix_mail_senders_approved_by_person_id'), ['approved_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_senders_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_senders_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('mail_attachments',
    sa.Column('message_id', sa.Integer(), nullable=False),
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('filename', sa.String(length=300), nullable=False),
    sa.Column('content_type', sa.String(length=100), nullable=True),
    sa.Column('size_bytes', sa.Integer(), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=True),
    sa.Column('file_path', sa.String(length=500), nullable=True),
    sa.Column('refused_reason', sa.String(length=300), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_mail_attachments_building_id_buildings')),
    sa.ForeignKeyConstraint(['message_id'], ['mail_messages.id'], name=op.f('fk_mail_attachments_message_id_mail_messages')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_mail_attachments'))
    )
    with op.batch_alter_table('mail_attachments') as batch_op:
        batch_op.create_index(batch_op.f('ix_mail_attachments_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_attachments_message_id'), ['message_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_mail_attachments_sha256'), ['sha256'], unique=False)

    op.create_table('utility_notices',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.Integer(), nullable=True),
    sa.Column('utility', sa.String(length=20), nullable=False),
    sa.Column('notice_type', sa.String(length=30), nullable=False),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('event_date', sa.Date(), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_utility_notices_building_id_buildings')),
    sa.ForeignKeyConstraint(['message_id'], ['mail_messages.id'], name=op.f('fk_utility_notices_message_id_mail_messages')),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_utility_notices_ticket_id_tickets')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_utility_notices'))
    )
    with op.batch_alter_table('utility_notices') as batch_op:
        batch_op.create_index(batch_op.f('ix_utility_notices_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_notices_message_id'), ['message_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_notices_ticket_id'), ['ticket_id'], unique=False)

    op.create_table('utility_bills',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.Integer(), nullable=True),
    sa.Column('attachment_id', sa.Integer(), nullable=True),
    sa.Column('source_file_path', sa.String(length=500), nullable=True),
    sa.Column('file_sha256', sa.String(length=64), nullable=True),
    sa.Column('utility', sa.String(length=20), nullable=False),
    sa.Column('supplier_name', sa.String(length=200), nullable=True),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('document_number', sa.String(length=60), nullable=True),
    sa.Column('period_start', sa.Date(), nullable=True),
    sa.Column('period_end', sa.Date(), nullable=True),
    sa.Column('amount_agorot', sa.Integer(), nullable=True),
    sa.Column('amount_net_agorot', sa.Integer(), nullable=True),
    sa.Column('vat_agorot', sa.Integer(), nullable=True),
    sa.Column('due_date', sa.Date(), nullable=True),
    sa.Column('issue_date', sa.Date(), nullable=True),
    sa.Column('consumption_milli', sa.Integer(), nullable=True),
    sa.Column('consumption_unit', sa.String(length=10), nullable=True),
    sa.Column('meter_number', sa.String(length=60), nullable=True),
    sa.Column('contract_number', sa.String(length=60), nullable=True),
    sa.Column('confidence', sa.Integer(), nullable=False),
    sa.Column('method', sa.String(length=40), nullable=True),
    sa.Column('issues_json', sa.JSON(), nullable=True),
    sa.Column('anomaly_json', sa.JSON(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('expense_id', sa.Integer(), nullable=True),
    sa.Column('confirmed_by_person_id', sa.Integer(), nullable=True),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['attachment_id'], ['mail_attachments.id'], name=op.f('fk_utility_bills_attachment_id_mail_attachments')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_utility_bills_building_id_buildings')),
    sa.ForeignKeyConstraint(['confirmed_by_person_id'], ['persons.id'], name=op.f('fk_utility_bills_confirmed_by_person_id_persons')),
    sa.ForeignKeyConstraint(['expense_id'], ['expenses.id'], name=op.f('fk_utility_bills_expense_id_expenses')),
    sa.ForeignKeyConstraint(['message_id'], ['mail_messages.id'], name=op.f('fk_utility_bills_message_id_mail_messages')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_utility_bills_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_utility_bills'))
    )
    with op.batch_alter_table('utility_bills') as batch_op:
        batch_op.create_index(batch_op.f('ix_utility_bills_attachment_id'), ['attachment_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_confirmed_by_person_id'), ['confirmed_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_expense_id'), ['expense_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_file_sha256'), ['file_sha256'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_message_id'), ['message_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_utility'), ['utility'], unique=False)
        batch_op.create_index(batch_op.f('ix_utility_bills_vendor_id'), ['vendor_id'], unique=False)


def downgrade() -> None:
    op.drop_table('utility_bills')
    op.drop_table('utility_notices')
    op.drop_table('mail_attachments')
    op.drop_table('mail_senders')
    op.drop_table('mail_messages')
    op.drop_table('mail_addresses')
