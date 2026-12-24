"""Property: the place inside the post town, as the address search gives it.

Revision ID: c6e8a0b2d4f7
Revises: a3c5e7f9b1d2
Create Date: 2026-12-24 01:45:00
"""
import sqlalchemy as sa

from alembic import op

revision = 'c6e8a0b2d4f7'
down_revision = 'a3c5e7f9b1d2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('properties', sa.Column('locality', sa.String(80), nullable=True))


def downgrade() -> None:
    op.drop_column('properties', 'locality')
