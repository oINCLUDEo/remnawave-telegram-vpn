"""add app_trials table and the kind of an app order

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-24

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0066'
down_revision: Union[str, None] = '0065'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'app_trials',
        sa.Column('hwid', sa.String(length=128), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_app_trials_user_id', 'app_trials', ['user_id'])
    op.add_column('app_orders', sa.Column('kind', sa.String(length=10), nullable=False, server_default='renew'))


def downgrade() -> None:
    op.drop_column('app_orders', 'kind')
    op.drop_table('app_trials')
