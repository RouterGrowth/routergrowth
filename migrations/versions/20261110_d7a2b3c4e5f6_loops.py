"""GTM loops: scheduled agent jobs and their runs (app/loops.py)."""
import sqlalchemy as sa
from alembic import op

revision = "d7a2b3c4e5f6"
down_revision = "c6f1a2b3d4e5"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("loops"):
        op.create_table(
            "loops",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("prompt", sa.Text(), nullable=False),
            sa.Column("schedule", sa.JSON(), nullable=False),
            sa.Column("max_cost_micro", sa.BigInteger(), nullable=False),
            sa.Column("table", sa.String(), nullable=True),
            sa.Column("notify", sa.String(), nullable=False),
            sa.Column("environment", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("paused_reason", sa.String(), nullable=True),
            sa.Column("created_by", sa.String(), nullable=True),
            sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("runs_count", sa.Integer(), nullable=False),
            sa.Column("failures", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_loops_organization_id"), "loops", ["organization_id"])
        op.create_index(op.f("ix_loops_status"), "loops", ["status"])
        op.create_index(op.f("ix_loops_next_run_at"), "loops", ["next_run_at"])
    if not inspector.has_table("loop_runs"):
        op.create_table(
            "loop_runs",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("loop_id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("trigger", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("headline", sa.String(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("new_count", sa.Integer(), nullable=True),
            sa.Column("drafts", sa.JSON(), nullable=False),
            sa.Column("steps", sa.Integer(), nullable=False),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("usage", sa.JSON(), nullable=True),
            sa.Column("model_micro", sa.BigInteger(), nullable=False),
            sa.Column("data_micro", sa.BigInteger(), nullable=False),
            sa.Column("error", sa.String(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["loop_id"], ["loops.id"]),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_loop_runs_loop_id"), "loop_runs", ["loop_id"])
        op.create_index(op.f("ix_loop_runs_organization_id"), "loop_runs", ["organization_id"])
        op.create_index(op.f("ix_loop_runs_status"), "loop_runs", ["status"])


def downgrade():
    op.drop_table("loop_runs")
    op.drop_table("loops")
