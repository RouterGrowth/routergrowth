"""US visitors to routergrowth.com, one row per address per day, for visitor identification
(app/site_visitors.py)."""
import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f6b7c8d9e0a1"
branch_labels = None
depends_on = None


def upgrade():
    if "site_visits" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "site_visits",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("ip_hash", sa.String(), nullable=False),
        sa.Column("ip", sa.String(), nullable=True),
        sa.Column("day", sa.String(), nullable=False),
        sa.Column("pages", sa.JSON(), nullable=True),
        sa.Column("referrer", sa.String(), nullable=True),
        sa.Column("tz", sa.String(), nullable=True),
        sa.Column("intent", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(), nullable=False, server_default="new"),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("spent_micro", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("ip_hash", "day", name="uq_site_visits_ip_day"),
    )
    for col in ("ip_hash", "day", "intent", "status", "checked_at"):
        op.create_index(f"ix_site_visits_{col}", "site_visits", [col])


def downgrade():
    op.drop_table("site_visits")
