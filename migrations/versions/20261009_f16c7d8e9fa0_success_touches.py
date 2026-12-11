"""Customer success log: who the operator wrote to, what was set aside, and
the failure alerts already sent (app/success.py)."""
import sqlalchemy as sa
from alembic import op

revision = "f16c7d8e9fa0"
down_revision = "e05b6c7d8e9f"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("success_touches"):
        return
    op.create_table(
        "success_touches",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("play", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("dedupe_key", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key"),
    )
    op.create_index(op.f("ix_success_touches_organization_id"), "success_touches", ["organization_id"])
    op.create_index(op.f("ix_success_touches_created_at"), "success_touches", ["created_at"])


def downgrade():
    op.drop_index(op.f("ix_success_touches_created_at"), table_name="success_touches")
    op.drop_index(op.f("ix_success_touches_organization_id"), table_name="success_touches")
    op.drop_table("success_touches")
