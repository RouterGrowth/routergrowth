"""Referral partners: per-referrer terms that replace the public program
(app/referrals.py, set with python -m app.ops.partners)."""
import sqlalchemy as sa
from alembic import op

revision = "b0c1d2e3f4a5"
down_revision = "a9b0c1d2e3f4"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("referral_partners"):
        return
    op.create_table(
        "referral_partners",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("commission_bps", sa.Integer(), nullable=False),
        sa.Column("commission_days", sa.Integer(), nullable=True),
        sa.Column("signup_bonus_micro", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_referral_partners_organization_id"), "referral_partners",
                    ["organization_id"], unique=True)


def downgrade():
    op.drop_index(op.f("ix_referral_partners_organization_id"), table_name="referral_partners")
    op.drop_table("referral_partners")
