"""The team's task board (/admin/tasks, app/admin_tasks.py): one row per card."""
import sqlalchemy as sa
from alembic import op

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade():
    if "admin_tasks" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "admin_tasks",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("priority", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=True),
        sa.Column("due_on", sa.String(), nullable=True),
        sa.Column("label", sa.String(), nullable=True),
        sa.Column("position", sa.Float(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_admin_tasks_board", "admin_tasks", ["status", "position"])


def downgrade():
    op.drop_index("ix_admin_tasks_board", table_name="admin_tasks")
    op.drop_table("admin_tasks")
