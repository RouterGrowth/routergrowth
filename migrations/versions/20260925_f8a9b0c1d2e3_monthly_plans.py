"""Monthly plans: the plan in effect on each workspace, the Stripe subscription
mirror and the paid plan periods that drive the discount (app/plans.py)."""
import sqlalchemy as sa
from alembic import op

revision = "f8a9b0c1d2e3"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    existing = {c["name"] for c in inspector.get_columns("organizations")}
    for name, type_ in (("plan", sa.String()), ("plan_markup_bps", sa.Integer()),
                        ("plan_until", sa.DateTime(timezone=True))):
        if name not in existing:
            op.add_column("organizations", sa.Column(name, type_, nullable=True))
    if not inspector.has_table("plan_subscriptions"):
        op.create_table(
            "plan_subscriptions",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("stripe_subscription_id", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("plan", sa.String(), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False),
            sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_plan_subscriptions_organization_id"), "plan_subscriptions",
                        ["organization_id"], unique=False)
        op.create_index(op.f("ix_plan_subscriptions_stripe_subscription_id"), "plan_subscriptions",
                        ["stripe_subscription_id"], unique=True)
    if not inspector.has_table("plan_periods"):
        op.create_table(
            "plan_periods",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("plan", sa.String(), nullable=False),
            sa.Column("markup_bps", sa.Integer(), nullable=False),
            sa.Column("stripe_subscription_id", sa.String(), nullable=True),
            sa.Column("stripe_invoice_id", sa.String(), nullable=False),
            sa.Column("amount_paid_cents", sa.Integer(), nullable=False),
            sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_reason", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_plan_periods_organization_id"), "plan_periods",
                        ["organization_id"], unique=False)
        op.create_index(op.f("ix_plan_periods_stripe_subscription_id"), "plan_periods",
                        ["stripe_subscription_id"], unique=False)
        op.create_index(op.f("ix_plan_periods_stripe_invoice_id"), "plan_periods",
                        ["stripe_invoice_id"], unique=True)


def downgrade():
    op.drop_index(op.f("ix_plan_periods_stripe_invoice_id"), table_name="plan_periods")
    op.drop_index(op.f("ix_plan_periods_stripe_subscription_id"), table_name="plan_periods")
    op.drop_index(op.f("ix_plan_periods_organization_id"), table_name="plan_periods")
    op.drop_table("plan_periods")
    op.drop_index(op.f("ix_plan_subscriptions_stripe_subscription_id"), table_name="plan_subscriptions")
    op.drop_index(op.f("ix_plan_subscriptions_organization_id"), table_name="plan_subscriptions")
    op.drop_table("plan_subscriptions")
    for name in ("plan_until", "plan_markup_bps", "plan"):
        op.drop_column("organizations", name)
