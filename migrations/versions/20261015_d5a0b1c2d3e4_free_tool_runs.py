"""Live free tools: the run ledger and cache (app/free_tools.py)."""
import sqlalchemy as sa
from alembic import op

revision = "d5a0b1c2d3e4"
down_revision = "c49fa0b1c2d3"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("free_tool_runs"):
        return
    op.create_table(
        "free_tool_runs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tool", sa.String(), nullable=False),
        sa.Column("input_key", sa.String(), nullable=False),
        sa.Column("input", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("client_ip", sa.String(), nullable=True),
        sa.Column("spent_micro", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    for col in ("tool", "input_key", "status", "client_ip", "created_at"):
        op.create_index(op.f(f"ix_free_tool_runs_{col}"), "free_tool_runs", [col])


def downgrade():
    op.drop_table("free_tool_runs")
