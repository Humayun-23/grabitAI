"""tamper-evident hash chain on audit_events

Revision ID: c1d4a7e9f203
Revises: a4f1d2e8c907
Create Date: 2026-09-03 12:00:00.000000

Each decision row carries prev_hash / event_hash (SHA256 over the canonical
event bytes chained to its predecessor). Both columns are nullable so existing
rows stay readable; rows with NULL hashes are "unchained legacy" and
verify_chain reports them instead of passing. Use
`python -m app.scripts.backfill_chain` to chain legacy sessions.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'c1d4a7e9f203'
down_revision: str | None = 'a4f1d2e8c907'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('audit_events', sa.Column('prev_hash', sa.String(length=64), nullable=True))
    op.add_column('audit_events', sa.Column('event_hash', sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('audit_events', 'event_hash')
    op.drop_column('audit_events', 'prev_hash')
