"""user password hash"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '828e1e56c314'
down_revision: Union[str, None] = 'b088811db661'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('password_hash', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'password_hash')
