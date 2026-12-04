"""package 3 (billing): credit allocations, clearing settlement link, budget and bank opening balance

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03 15:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('buildings', sa.Column('monthly_budget_agorot', sa.Integer(), nullable=True))
    op.add_column('buildings', sa.Column('opening_bank_balance_agorot', sa.Integer(), nullable=True))
    op.add_column('payments', sa.Column('settled_bank_transaction_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_payments_settled_bank_transaction_id'), 'payments',
                    ['settled_bank_transaction_id'], unique=False)
    # an allocation without a charge is the unit's credit balance (overpayment)
    with op.batch_alter_table('payment_allocations', schema=None) as batch_op:
        batch_op.alter_column('charge_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # Credit rows cannot be kept once charge_id is mandatory again.
    op.execute("DELETE FROM payment_allocations WHERE charge_id IS NULL")
    with op.batch_alter_table('payment_allocations', schema=None) as batch_op:
        batch_op.alter_column('charge_id', existing_type=sa.Integer(), nullable=False)
    op.drop_index(op.f('ix_payments_settled_bank_transaction_id'), table_name='payments')
    op.drop_column('payments', 'settled_bank_transaction_id')
    op.drop_column('buildings', 'opening_bank_balance_agorot')
    op.drop_column('buildings', 'monthly_budget_agorot')
