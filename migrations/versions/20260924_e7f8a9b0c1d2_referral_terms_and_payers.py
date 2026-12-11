"""Referral program: each workspace keeps the bonus minimum it signed up under,
and the cards seen on each workspace catch a referral between one payer's accounts."""
import sqlalchemy as sa
from alembic import op

revision = "e7f8a9b0c1d2"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "referral_min_topup_micro" not in {c["name"] for c in inspector.get_columns("organizations")}:
        op.add_column("organizations", sa.Column("referral_min_topup_micro", sa.Integer(), nullable=True))
    if not inspector.has_table("payment_fingerprints"):
        op.create_table(
            "payment_fingerprints",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("fingerprint", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "fingerprint"),
        )
        op.create_index(op.f("ix_payment_fingerprints_organization_id"), "payment_fingerprints",
                        ["organization_id"], unique=False)
        op.create_index(op.f("ix_payment_fingerprints_fingerprint"), "payment_fingerprints",
                        ["fingerprint"], unique=False)


def downgrade():
    op.drop_index(op.f("ix_payment_fingerprints_fingerprint"), table_name="payment_fingerprints")
    op.drop_index(op.f("ix_payment_fingerprints_organization_id"), table_name="payment_fingerprints")
    op.drop_table("payment_fingerprints")
    op.drop_column("organizations", "referral_min_topup_micro")
