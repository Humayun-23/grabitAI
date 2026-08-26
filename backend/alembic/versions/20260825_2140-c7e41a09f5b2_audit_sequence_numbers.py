"""audit per-session sequence ordering

Revision ID: c7e41a09f5b2
Revises: b3f7c2d91e04
Create Date: 2026-08-25 21:40:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'c7e41a09f5b2'
down_revision: str | None = 'b3f7c2d91e04'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'audit_session_counters',
        sa.Column('session_id', sa.String(length=64), nullable=False),
        sa.Column('last_sequence', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('session_id'),
    )
    # backfill: per-session chronological rank of everything already stored
    op.execute(
        """
        UPDATE audit_events AS ae
        SET sequence_number = sub.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY id) AS rn
            FROM audit_events
        ) AS sub
        WHERE ae.id = sub.id
        """
    )
    op.alter_column('audit_events', 'sequence_number', existing_type=sa.Integer(), nullable=False)
    op.create_index(
        'ix_audit_events_session_seq',
        'audit_events',
        ['session_id', 'sequence_number'],
        unique=False,
    )
    # seed allocators so the next event per session continues the sequence
    op.execute(
        """
        INSERT INTO audit_session_counters (session_id, last_sequence)
        SELECT session_id, MAX(sequence_number)
        FROM audit_events
        WHERE session_id IS NOT NULL
        GROUP BY session_id
        ON CONFLICT (session_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index('ix_audit_events_session_seq', table_name='audit_events')
    op.drop_column('audit_events', 'sequence_number')
    op.drop_table('audit_session_counters')
