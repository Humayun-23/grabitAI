"""audit stream fields and order session attribution

Revision ID: b3f7c2d91e04
Revises: 249c35e53de7
Create Date: 2026-08-25 19:12:44.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = 'b3f7c2d91e04'
down_revision: str | None = '249c35e53de7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # event_type -> step; detail promoted to JSONB per the live-trace contract.
    op.alter_column('audit_events', 'event_type', new_column_name='step')
    op.alter_column(
        'audit_events', 'detail', type_=JSONB(), postgresql_using='detail::jsonb'
    )
    op.add_column(
        'audit_events', sa.Column('session_id', sa.String(length=64), nullable=True)
    )
    op.add_column(
        'audit_events',
        sa.Column('status', sa.String(length=16), nullable=False, server_default='ok'),
    )
    op.create_index(
        op.f('ix_audit_events_session_id'), 'audit_events', ['session_id'], unique=False
    )
    # Orders carry the buyer session so signature-verified payment events can
    # be attributed to a session channel after the fact.
    op.add_column('orders', sa.Column('session_id', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_orders_session_id'), 'orders', ['session_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_orders_session_id'), table_name='orders')
    op.drop_column('orders', 'session_id')
    op.drop_index(op.f('ix_audit_events_session_id'), table_name='audit_events')
    op.drop_column('audit_events', 'status')
    op.drop_column('audit_events', 'session_id')
    op.alter_column('audit_events', 'detail', type_=sa.JSON())
    op.alter_column('audit_events', 'step', new_column_name='event_type')
