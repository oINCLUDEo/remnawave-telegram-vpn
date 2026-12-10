"""add analytics_events table

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-10

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = '0059'
down_revision: Union[str, None] = '0058'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'analytics_events',
        sa.Column('event_id', sa.String(length=36), primary_key=True),
        sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
        sa.Column('update_id', sa.BigInteger(), nullable=True),
        sa.Column('tg_id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('event', sa.String(length=32), nullable=False),
        sa.Column('screen', sa.String(length=80), nullable=True),
        sa.Column('sub_state', sa.String(length=16), nullable=True),
        sa.Column('props', JSONB(), nullable=False, server_default='{}'),
        sa.Column('schema_ver', sa.Integer(), nullable=False),
        sa.Column('is_internal', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index('ix_analytics_events_ts', 'analytics_events', ['ts'])
    op.create_index('ix_analytics_events_tg_ts', 'analytics_events', ['tg_id', 'ts'])
    op.create_index('ix_analytics_events_event_ts', 'analytics_events', ['event', 'ts'])


def downgrade() -> None:
    op.drop_table('analytics_events')
