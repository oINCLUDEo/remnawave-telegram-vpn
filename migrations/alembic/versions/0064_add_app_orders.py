"""add app_orders table

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-21

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0064'
down_revision: Union[str, None] = '0063'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'app_orders',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('hwid', sa.String(length=128), nullable=False),
        sa.Column(
            'subscription_id', sa.Integer(), sa.ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True
        ),
        sa.Column('tariff_id', sa.Integer(), nullable=False),
        sa.Column('days', sa.Integer(), nullable=False),
        sa.Column('price_kopeks', sa.Integer(), nullable=False),
        sa.Column('to_pay_kopeks', sa.Integer(), nullable=False),
        sa.Column('personal_discount', sa.Boolean(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('reason', sa.String(length=20), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(length=16), nullable=False, unique=True),
        sa.Column('pay_url', sa.Text(), nullable=True),
        sa.Column('paid_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_app_orders_user_id', 'app_orders', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_app_orders_user_id', table_name='app_orders')
    op.drop_table('app_orders')
