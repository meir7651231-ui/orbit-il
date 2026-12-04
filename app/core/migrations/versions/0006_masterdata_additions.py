"""package 9 (master-data screens): units.active, recurring_tasks.paused

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-04 12:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A unit taken out of use keeps its history; it gets no new charges (app.billing.charges).
    op.add_column('units', sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False))
    # A paused recurring task opens no tickets (app.dispatch.recurring.open_due).
    op.add_column('recurring_tasks', sa.Column('paused', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('recurring_tasks') as batch:
        batch.drop_column('paused')
    with op.batch_alter_table('units') as batch:
        batch.drop_column('active')
