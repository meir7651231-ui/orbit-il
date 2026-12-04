"""package 10, feature 2: official weather warnings and the preparation runs of each building;
the periodic-inspection calendar (on top of recurring_tasks)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04 18:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('weather_warnings',
    sa.Column('external_id', sa.String(length=100), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('hazard', sa.String(length=20), nullable=False),
    sa.Column('level', sa.String(length=10), nullable=False),
    sa.Column('advance', sa.Boolean(), nullable=False),
    sa.Column('title', sa.String(length=300), nullable=True),
    sa.Column('text', sa.Text(), nullable=True),
    sa.Column('areas_json', sa.JSON(), nullable=True),
    sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ends_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_weather_warnings')),
    sa.UniqueConstraint('external_id', name=op.f('uq_weather_warnings_external_id'))
    )
    with op.batch_alter_table('weather_warnings') as batch_op:
        batch_op.create_index(batch_op.f('ix_weather_warnings_hazard'), ['hazard'], unique=False)

    op.create_table('weather_runs',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('hazard', sa.String(length=20), nullable=False),
    sa.Column('event_date', sa.Date(), nullable=False),
    sa.Column('level', sa.String(length=10), nullable=False),
    sa.Column('warning_id', sa.Integer(), nullable=True),
    sa.Column('ticket_ids_json', sa.JSON(), nullable=True),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_weather_runs_building_id_buildings')),
    sa.ForeignKeyConstraint(['warning_id'], ['weather_warnings.id'], name=op.f('fk_weather_runs_warning_id_weather_warnings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_weather_runs')),
    sa.UniqueConstraint('building_id', 'hazard', 'event_date', name=op.f('uq_weather_runs_building_id'))
    )
    with op.batch_alter_table('weather_runs') as batch_op:
        batch_op.create_index(batch_op.f('ix_weather_runs_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_weather_runs_warning_id'), ['warning_id'], unique=False)

    op.create_table('weather_settings',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('areas_json', sa.JSON(), nullable=True),
    sa.Column('min_level', sa.String(length=10), nullable=False),
    sa.Column('notify_residents', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('tasks_json', sa.JSON(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_weather_settings_building_id_buildings')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_weather_settings')),
    sa.UniqueConstraint('building_id', name=op.f('uq_weather_settings_building_id'))
    )

    op.create_table('building_inspections',
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('type_key', sa.String(length=40), nullable=False),
    sa.Column('applicable', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('interval_months', sa.Integer(), nullable=True),
    sa.Column('vendor_id', sa.Integer(), nullable=True),
    sa.Column('recurring_task_id', sa.Integer(), nullable=True),
    sa.Column('last_done_on', sa.Date(), nullable=True),
    sa.Column('next_due', sa.Date(), nullable=True),
    sa.Column('certificate_file_path', sa.String(length=500), nullable=True),
    sa.Column('awaiting_certificate_ticket_id', sa.Integer(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['awaiting_certificate_ticket_id'], ['tickets.id'], name=op.f('fk_building_inspections_awaiting_certificate_ticket_id_tickets')),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_building_inspections_building_id_buildings')),
    sa.ForeignKeyConstraint(['recurring_task_id'], ['recurring_tasks.id'], name=op.f('fk_building_inspections_recurring_task_id_recurring_tasks')),
    sa.ForeignKeyConstraint(['vendor_id'], ['vendors.id'], name=op.f('fk_building_inspections_vendor_id_vendors')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_building_inspections')),
    sa.UniqueConstraint('building_id', 'type_key', name=op.f('uq_building_inspections_building_id'))
    )
    with op.batch_alter_table('building_inspections') as batch_op:
        batch_op.create_index(batch_op.f('ix_building_inspections_awaiting_certificate_ticket_id'), ['awaiting_certificate_ticket_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_building_inspections_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_building_inspections_recurring_task_id'), ['recurring_task_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_building_inspections_vendor_id'), ['vendor_id'], unique=False)

    op.create_table('inspection_records',
    sa.Column('inspection_id', sa.Integer(), nullable=False),
    sa.Column('building_id', sa.Integer(), nullable=False),
    sa.Column('done_on', sa.Date(), nullable=False),
    sa.Column('certificate_file_path', sa.String(length=500), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('recorded_by_person_id', sa.Integer(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['building_id'], ['buildings.id'], name=op.f('fk_inspection_records_building_id_buildings')),
    sa.ForeignKeyConstraint(['inspection_id'], ['building_inspections.id'], name=op.f('fk_inspection_records_inspection_id_building_inspections')),
    sa.ForeignKeyConstraint(['recorded_by_person_id'], ['persons.id'], name=op.f('fk_inspection_records_recorded_by_person_id_persons')),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], name=op.f('fk_inspection_records_ticket_id_tickets')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_inspection_records'))
    )
    with op.batch_alter_table('inspection_records') as batch_op:
        batch_op.create_index(batch_op.f('ix_inspection_records_building_id'), ['building_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_inspection_records_inspection_id'), ['inspection_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_inspection_records_recorded_by_person_id'), ['recorded_by_person_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_inspection_records_ticket_id'), ['ticket_id'], unique=False)


def downgrade() -> None:
    op.drop_table('inspection_records')
    op.drop_table('building_inspections')
    op.drop_table('weather_settings')
    op.drop_table('weather_runs')
    op.drop_table('weather_warnings')
