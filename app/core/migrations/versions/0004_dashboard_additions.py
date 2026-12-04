"""package 6 (dashboard): users.sessions_valid_from, for server-side session revocation

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03 22:30:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Session tokens issued at or before this moment are refused (logout, deactivation).
    op.add_column('users', sa.Column('sessions_valid_from', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'sessions_valid_from')
