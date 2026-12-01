"""switch to High Low Spread mode, add preferred_pair and spread columns, drop single-active-signal lock

Revision ID: 0011_high_low_spread_mode
Revises: 0010_lead_funnel_and_discipline
"""

from alembic import op
import sqlalchemy as sa

revision = '0011_high_low_spread_mode'
down_revision = '0010_lead_funnel_and_discipline'
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_signal_indexes = {ix['name'] for ix in inspector.get_indexes('signals')}
    if 'uq_signals_current_per_user' in existing_signal_indexes:
        op.drop_index('uq_signals_current_per_user', table_name='signals')

    user_cols = {c['name'] for c in inspector.get_columns('users')}
    if 'preferred_pair' not in user_cols:
        with op.batch_alter_table('users') as batch_op:
            batch_op.add_column(sa.Column('preferred_pair', sa.String(length=40), nullable=False, server_default='BTC/USD'))

    sig_cols = {c['name'] for c in inspector.get_columns('signals')}
    with op.batch_alter_table('signals') as batch_op:
        if 'delay_seconds' not in sig_cols:
            batch_op.add_column(sa.Column('delay_seconds', sa.Integer(), nullable=True))
        if 'spread_value' not in sig_cols:
            batch_op.add_column(sa.Column('spread_value', sa.Float(), nullable=True))
        if 'payout_pct' not in sig_cols:
            batch_op.add_column(sa.Column('payout_pct', sa.Float(), nullable=True))
        if 'target_price' not in sig_cols:
            batch_op.add_column(sa.Column('target_price', sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('signals') as batch_op:
        batch_op.drop_column('target_price')
        batch_op.drop_column('payout_pct')
        batch_op.drop_column('spread_value')
        batch_op.drop_column('delay_seconds')

    with op.batch_alter_table('users') as batch_op:
        batch_op.drop_column('preferred_pair')

    op.create_index(
        'uq_signals_current_per_user',
        'signals',
        ['requested_by_user_id'],
        unique=True,
        postgresql_where=sa.text(
            "requested_by_user_id IS NOT NULL AND status IN ('WAITING_ENTRY', 'ACTIVE')"
        ),
        sqlite_where=sa.text(
            "requested_by_user_id IS NOT NULL AND status IN ('WAITING_ENTRY', 'ACTIVE')"
        ),
    )
