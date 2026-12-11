"""MCP tool calls counted per workspace until its first run (app/first_run.py)."""
import sqlalchemy as sa
from alembic import op

revision = "f7c2d3e4f5a6"
down_revision = "e6b1c2d3e4f5"
branch_labels = None
depends_on = None


def upgrade():
    if "agent_calls" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("organizations")}:
        op.add_column("organizations", sa.Column("agent_calls", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("organizations", "agent_calls")
