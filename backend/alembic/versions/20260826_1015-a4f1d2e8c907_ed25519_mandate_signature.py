"""ed25519 mandate signature columns on delegated_policies

Revision ID: a4f1d2e8c907
Revises: c7e41a09f5b2
Create Date: 2026-08-26 10:15:00.000000

Only PUBLIC mandate material is persisted: the Ed25519 public key (32 bytes)
and the signature (64 bytes) over the canonical policy constraints. The
private key never reaches the database. Existing rows predate mandate
signing; both columns are nullable and the policy engine treats a missing
signature as an integrity failure, so legacy rows must be re-issued signed.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'a4f1d2e8c907'
down_revision: str | None = 'c7e41a09f5b2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('delegated_policies', sa.Column('public_key', sa.LargeBinary(length=32), nullable=True))
    op.add_column('delegated_policies', sa.Column('signature', sa.LargeBinary(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('delegated_policies', 'signature')
    op.drop_column('delegated_policies', 'public_key')
