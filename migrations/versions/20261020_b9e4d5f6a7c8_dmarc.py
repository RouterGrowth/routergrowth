"""DMARC report monitoring: monitored domains and their aggregate reports (app/dmarc.py)."""
import sqlalchemy as sa
from alembic import op

revision = "b9e4d5f6a7c8"
down_revision = "a8d3c4e5f6b7"
branch_labels = None
depends_on = None


def upgrade():
    existing = sa.inspect(op.get_bind())
    if not existing.has_table("dmarc_monitors"):
        op.create_table(
            "dmarc_monitors",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("domain", sa.String(), nullable=False),
            sa.Column("token", sa.String(), nullable=False),
            sa.Column("stopped", sa.Boolean(), nullable=False),
            sa.Column("dns_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_report_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reports_count", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "domain"),
            sa.UniqueConstraint("token"),
        )
        op.create_index(op.f("ix_dmarc_monitors_organization_id"), "dmarc_monitors", ["organization_id"])
        op.create_index(op.f("ix_dmarc_monitors_domain"), "dmarc_monitors", ["domain"])
    if not existing.has_table("dmarc_reports"):
        op.create_table(
            "dmarc_reports",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("monitor_id", sa.String(), nullable=False),
            sa.Column("domain", sa.String(), nullable=False),
            sa.Column("reporter", sa.String(), nullable=False),
            sa.Column("reporter_email", sa.String(), nullable=True),
            sa.Column("report_id", sa.String(), nullable=False),
            sa.Column("date_begin", sa.DateTime(timezone=True), nullable=False),
            sa.Column("date_end", sa.DateTime(timezone=True), nullable=False),
            sa.Column("policy", sa.JSON(), nullable=True),
            sa.Column("messages", sa.Integer(), nullable=False),
            sa.Column("passed", sa.Integer(), nullable=False),
            sa.Column("rows", sa.JSON(), nullable=True),
            sa.Column("source", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.ForeignKeyConstraint(["monitor_id"], ["dmarc_monitors.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("monitor_id", "reporter", "report_id"),
        )
        op.create_index(op.f("ix_dmarc_reports_organization_id"), "dmarc_reports", ["organization_id"])
        op.create_index(op.f("ix_dmarc_reports_monitor_id"), "dmarc_reports", ["monitor_id"])
        op.create_index("ix_dmarc_reports_monitor_end", "dmarc_reports", ["monitor_id", "date_end"])


def downgrade():
    op.drop_table("dmarc_reports")
    op.drop_table("dmarc_monitors")
