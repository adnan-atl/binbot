"""Streets' bin days saved ahead, for when their council isn't answering (services/saved_days.py).

Revision ID: a3c5e7f9b1d2
Revises: d1f3b5a7c9e2
Create Date: 2026-12-23 20:20:00
"""
import sqlalchemy as sa

from alembic import op

revision = 'a3c5e7f9b1d2'
down_revision = 'd1f3b5a7c9e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'saved_rounds',
        sa.Column('id', sa.String(length=32), primary_key=True),
        sa.Column('gss_code', sa.String(length=12), nullable=False),
        sa.Column('postcode', sa.String(length=10), nullable=False),
        sa.Column('homes', sa.JSON(), nullable=False),
        sa.Column('visits', sa.JSON(), nullable=False),
        sa.Column('ready', sa.Boolean(), nullable=False),
        sa.Column('misses', sa.Integer(), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('gss_code', 'postcode'),
    )
    op.create_index('ix_saved_rounds_due', 'saved_rounds', ['gss_code', 'due_at'])


def downgrade() -> None:
    op.drop_table('saved_rounds')
