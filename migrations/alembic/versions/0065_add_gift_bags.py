"""add gift bags

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-25

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0065'
down_revision: Union[str, None] = '0064'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'gift_bags',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column('code', sa.String(length=16), nullable=False, unique=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('cards_stale', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        'gift_bag_shares',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('bag_id', sa.Integer(), sa.ForeignKey('gift_bags.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column(
            'subscription_id', sa.Integer(), sa.ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True
        ),
        sa.Column('days', sa.Integer(), nullable=False),
        sa.Column('card_id', sa.String(length=64), nullable=True),
        sa.Column('was_known', sa.Boolean(), nullable=False),
        sa.Column('taken_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('connected_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('reminded_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('bag_id', 'days', name='uq_gift_bag_shares_bag_days'),
    )
    op.create_index('ix_gift_bag_shares_subscription_id', 'gift_bag_shares', ['subscription_id'])
    op.create_table(
        'gift_bag_cards',
        sa.Column('inline_message_id', sa.String(length=64), primary_key=True),
        sa.Column('bag_id', sa.Integer(), sa.ForeignKey('gift_bags.id', ondelete='CASCADE'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_gift_bag_cards_bag_id', 'gift_bag_cards', ['bag_id'])


def downgrade() -> None:
    op.drop_table('gift_bag_cards')
    op.drop_table('gift_bag_shares')
    op.drop_table('gift_bags')
