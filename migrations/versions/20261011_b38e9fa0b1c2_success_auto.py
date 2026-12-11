"""Automatic success emails: the outbox, the per-message switch and the
opt-out (app/success_auto.py)."""
import sqlalchemy as sa
from alembic import op

revision = "b38e9fa0b1c2"
down_revision = "a27d8e9fa0b1"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("success_messages"):
        op.create_table(
            "success_messages",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("play", sa.String(), nullable=False),
            sa.Column("to_email", sa.String(), nullable=False),
            sa.Column("subject", sa.String(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("personalized", sa.Boolean(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("error", sa.String(), nullable=True),
            sa.Column("touch_id", sa.String(), nullable=True),
            sa.Column("dedupe_key", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("dedupe_key"),
        )
        op.create_index(op.f("ix_success_messages_organization_id"), "success_messages", ["organization_id"])
        op.create_index(op.f("ix_success_messages_created_at"), "success_messages", ["created_at"])
    if not inspector.has_table("success_auto_modes"):
        op.create_table(
            "success_auto_modes",
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("mode", sa.String(), nullable=False),
            sa.Column("updated_by", sa.String(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("reason"),
        )
    if "success_opt_out_at" not in {c["name"] for c in inspector.get_columns("users")}:
        op.add_column("users", sa.Column("success_opt_out_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("users", "success_opt_out_at")
    op.drop_table("success_auto_modes")
    op.drop_index(op.f("ix_success_messages_created_at"), table_name="success_messages")
    op.drop_index(op.f("ix_success_messages_organization_id"), table_name="success_messages")
    op.drop_table("success_messages")
