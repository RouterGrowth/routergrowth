"""x402 payments: USDC top-ups paid over HTTP 402 (POST /v1/wallet/topups/x402,
app/x402.py), one row per signed authorization presented."""
import sqlalchemy as sa
from alembic import op

revision = "ce3f4a5b6c7d"
down_revision = "bd2e3f4a5b6c"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("x402_payments"):
        return
    op.create_table(
        "x402_payments",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("api_key_id", sa.String(), nullable=True),
        sa.Column("network", sa.String(), nullable=False),
        sa.Column("asset", sa.String(), nullable=False),
        sa.Column("pay_to", sa.String(), nullable=False),
        sa.Column("payer", sa.String(), nullable=False),
        sa.Column("nonce", sa.String(), nullable=False),
        sa.Column("amount_micro", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("transaction", sa.String(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("stripe_payment_intent_id", sa.String(), nullable=True),
        sa.Column("stripe_error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("network", "payer", "nonce"),
    )
    op.create_index(op.f("ix_x402_payments_organization_id"), "x402_payments", ["organization_id"])
    op.create_index(op.f("ix_x402_payments_payer"), "x402_payments", ["payer"])
    op.create_index(op.f("ix_x402_payments_status"), "x402_payments", ["status"])
    op.create_index(op.f("ix_x402_payments_transaction"), "x402_payments", ["transaction"])
    op.create_index(op.f("ix_x402_payments_stripe_payment_intent_id"), "x402_payments",
                    ["stripe_payment_intent_id"])


def downgrade():
    op.drop_index(op.f("ix_x402_payments_stripe_payment_intent_id"), table_name="x402_payments")
    op.drop_index(op.f("ix_x402_payments_transaction"), table_name="x402_payments")
    op.drop_index(op.f("ix_x402_payments_status"), table_name="x402_payments")
    op.drop_index(op.f("ix_x402_payments_payer"), table_name="x402_payments")
    op.drop_index(op.f("ix_x402_payments_organization_id"), table_name="x402_payments")
    op.drop_table("x402_payments")
