"""async runs (routing_opts on api_runs) and the daily spend guard"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c1d2e3f4a5b6'
down_revision: Union[str, None] = '828e1e56c314'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "routing_opts" not in {c["name"] for c in insp.get_columns("api_runs")}:
        op.add_column("api_runs", sa.Column("routing_opts", sa.JSON(), nullable=True))
    if not insp.has_table("spend_guards"):
        op.create_table(
            "spend_guards",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("daily_limit_micro", sa.Integer(), nullable=False, server_default="25000000"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_spend_guards_organization_id", "spend_guards", ["organization_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_spend_guards_organization_id", table_name="spend_guards")
    op.drop_table("spend_guards")
    op.drop_column("api_runs", "routing_opts")
