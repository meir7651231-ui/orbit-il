"""package 8 (go-live): leads consent / contact columns; buildings end-of-service dates

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04 00:30:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # leads: proposed by package 7 (docs/wp7-handoff.md). The consent moves from audit_log only
    # onto the row itself (the audit entry is still written).
    op.add_column('leads', sa.Column('consent_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('leads', sa.Column('consent_version', sa.String(length=40), nullable=True))
    op.add_column('leads', sa.Column('notes', sa.Text(), nullable=True))
    op.add_column('leads', sa.Column('city', sa.String(length=100), nullable=True))
    op.add_column('leads', sa.Column('email', sa.String(length=200), nullable=True))
    op.add_column('leads', sa.Column('do_not_contact_at', sa.DateTime(timezone=True), nullable=True))
    # buildings: the end of the engagement (plan 4.8). Residents' personal data is anonymised
    # ANONYMIZE_AFTER_DAYS after end_date (plan 2.6); anonymized_at marks that it was done.
    op.add_column('buildings', sa.Column('offboarding_notice_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('buildings', sa.Column('end_date', sa.Date(), nullable=True))
    op.add_column('buildings', sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('buildings', sa.Column('anonymized_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for column in ('anonymized_at', 'closed_at', 'end_date', 'offboarding_notice_at'):
        op.drop_column('buildings', column)
    for column in ('do_not_contact_at', 'email', 'city', 'notes', 'consent_version', 'consent_at'):
        op.drop_column('leads', column)
