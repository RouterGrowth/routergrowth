"""raw provider endpoints: provider_endpoints table, nullable capability and
endpoint column on api_runs, per-run limit on spend_guards"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'e5f6a7b8c9d0'
down_revision: Union[str, None] = 'd4e5f6a7b8c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    run_cols = {c["name"] for c in insp.get_columns("api_runs")}
    with op.batch_alter_table("api_runs") as batch:
        batch.alter_column("capability", existing_type=sa.String(), nullable=True)
        if "endpoint" not in run_cols:
            batch.add_column(sa.Column("endpoint", sa.String(), nullable=True))
    if "endpoint" not in run_cols:
        op.create_index("ix_api_runs_endpoint", "api_runs", ["endpoint"])
    if "per_run_limit_micro" not in {c["name"] for c in insp.get_columns("spend_guards")}:
        op.add_column("spend_guards", sa.Column("per_run_limit_micro", sa.Integer(), nullable=True))
    if not insp.has_table("provider_endpoints"):
        op.create_table(
            "provider_endpoints",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("provider", sa.String(), nullable=False),
            sa.Column("endpoint", sa.String(), nullable=False),
            sa.Column("method", sa.String(), nullable=False, server_default="POST"),
            sa.Column("title", sa.String(), nullable=False, server_default=""),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("tags", sa.JSON(), nullable=True),
            sa.Column("input", sa.JSON(), nullable=True),
            sa.Column("example", sa.JSON(), nullable=True),
            sa.Column("cost", sa.JSON(), nullable=True),
            sa.Column("meta", sa.JSON(), nullable=True),
            sa.Column("source", sa.String(), nullable=False, server_default="manual"),
            sa.Column("status", sa.String(), nullable=False, server_default="active"),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("provider", "endpoint", name="uq_provider_endpoint"),
        )
        op.create_index("ix_provider_endpoints_provider", "provider_endpoints", ["provider"])
        op.create_index("ix_provider_endpoints_endpoint", "provider_endpoints", ["endpoint"])
        op.create_index("ix_provider_endpoints_status", "provider_endpoints", ["status"])


def downgrade() -> None:
    op.drop_index("ix_provider_endpoints_status", table_name="provider_endpoints")
    op.drop_index("ix_provider_endpoints_endpoint", table_name="provider_endpoints")
    op.drop_index("ix_provider_endpoints_provider", table_name="provider_endpoints")
    op.drop_table("provider_endpoints")
    op.drop_column("spend_guards", "per_run_limit_micro")
    op.drop_index("ix_api_runs_endpoint", table_name="api_runs")
    with op.batch_alter_table("api_runs") as batch:
        batch.drop_column("endpoint")
        batch.alter_column("capability", existing_type=sa.String(), nullable=False)
