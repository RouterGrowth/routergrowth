"""Model usage: one row per booking of an agent model's tokens, with the
person and the purpose (app/model_usage.py), read by the admin page."""
import sqlalchemy as sa
from alembic import op

revision = "e5a6b7c8d9f0"
down_revision = "d4f5a6b7c8e9"
branch_labels = None
depends_on = None


def upgrade():
    if "model_usage" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "model_usage",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("reference", sa.String(), nullable=False),
        sa.Column("cost_micro", sa.BigInteger(), nullable=False),
        sa.Column("charged_micro", sa.BigInteger(), nullable=False),
        sa.Column("billed_micro", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_model_usage_organization_id", "model_usage", ["organization_id"])
    op.create_index("ix_model_usage_reference", "model_usage", ["reference"])
    op.create_index("ix_model_usage_created_at", "model_usage", ["created_at"])


def downgrade():
    op.drop_table("model_usage")
