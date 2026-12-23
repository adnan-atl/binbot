"""Outbox: was it something they didn't ask for? The weekly limit counts these.

Revision ID: d1f3b5a7c9e2
Revises: b2d4f6a8c0e1
Create Date: 2026-12-23 16:10:00
"""
import sqlalchemy as sa

from alembic import op

revision = 'd1f3b5a7c9e2'
down_revision = 'b2d4f6a8c0e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('outbox', sa.Column('unasked', sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column('outbox', 'unasked')
