"""package 4 (resident agent): outbox.essential, for the "הסר" (essential_only) rule

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03 18:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('outbox', sa.Column('essential', sa.Boolean(), nullable=False, server_default=sa.false()))
    # Rows that are still waiting were queued under the old rule (no "הסר" check); they are
    # marked essential so that they are delivered exactly as they would have been before.
    outbox = sa.table('outbox', sa.column('essential', sa.Boolean()), sa.column('status', sa.String()))
    op.execute(outbox.update().where(outbox.c.status == 'queued').values(essential=sa.true()))


def downgrade() -> None:
    op.drop_column('outbox', 'essential')
