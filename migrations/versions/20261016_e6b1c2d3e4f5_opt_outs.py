"""Platform-wide privacy opt-outs and the requests behind them (app/optouts.py)."""
import sqlalchemy as sa
from alembic import op

revision = "e6b1c2d3e4f5"
down_revision = "d5a0b1c2d3e4"
branch_labels = None
depends_on = None


def upgrade():
    existing = sa.inspect(op.get_bind())
    if not existing.has_table("opt_outs"):
        op.create_table(
            "opt_outs",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.Column("source", sa.String(), nullable=False),
            sa.Column("requested_by", sa.String(), nullable=True),
            sa.Column("request_id", sa.String(), nullable=True),
            sa.Column("note", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("kind", "value"),
        )
        op.create_index(op.f("ix_opt_outs_value"), "opt_outs", ["value"])
    if not existing.has_table("opt_out_requests"):
        op.create_table(
            "opt_out_requests",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("email", sa.String(), nullable=False),
            sa.Column("identifiers", sa.JSON(), nullable=True),
            sa.Column("token_hash", sa.String(), nullable=False),
            sa.Column("client_ip", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("removed", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("token_hash"),
        )
        for col in ("email", "client_ip", "created_at"):
            op.create_index(op.f(f"ix_opt_out_requests_{col}"), "opt_out_requests", [col])


def downgrade():
    op.drop_table("opt_out_requests")
    op.drop_table("opt_outs")
