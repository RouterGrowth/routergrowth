"""oauth token family (refresh token reuse detection)"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f6a7b8c9d0e1'
down_revision: Union[str, None] = 'e5f6a7b8c9d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("oauth_tokens")}
    if "family_id" not in columns:
        op.add_column("oauth_tokens", sa.Column("family_id", sa.String(), nullable=True))
    indexes = {i["name"] for i in inspector.get_indexes("oauth_tokens")}
    if "ix_oauth_tokens_family_id" not in indexes:
        op.create_index("ix_oauth_tokens_family_id", "oauth_tokens", ["family_id"])


def downgrade() -> None:
    op.drop_index("ix_oauth_tokens_family_id", table_name="oauth_tokens")
    op.drop_column("oauth_tokens", "family_id")
