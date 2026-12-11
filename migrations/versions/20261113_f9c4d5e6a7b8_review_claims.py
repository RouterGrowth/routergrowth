"""Review rewards: one claim per workspace and platform (app/review_rewards.py)."""
import sqlalchemy as sa
from alembic import op

revision = "f9c4d5e6a7b8"
down_revision = "e8b3c4d5f6a7"
branch_labels = None
depends_on = None


def upgrade():
    if "review_claims" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "review_claims",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("platform", sa.String(), nullable=False),
        sa.Column("review_url", sa.String(), nullable=False),
        sa.Column("url_key", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("reward_micro", sa.BigInteger(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "platform"),
    )
    op.create_index("ix_review_claims_organization_id", "review_claims", ["organization_id"])
    op.create_index("ix_review_claims_url_key", "review_claims", ["url_key"])
    op.create_index("ix_review_claims_status", "review_claims", ["status"])


def downgrade():
    op.drop_table("review_claims")
