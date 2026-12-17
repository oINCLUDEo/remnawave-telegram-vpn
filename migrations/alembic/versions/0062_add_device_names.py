"""add device_names table

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-17

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0062'
down_revision: Union[str, None] = '0061'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'device_names',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('hwid', sa.String(length=255), primary_key=True),
        sa.Column('name', sa.String(length=60), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('device_names')
