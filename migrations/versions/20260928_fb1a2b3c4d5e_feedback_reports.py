"""Feedback reports: bugs and missing capabilities filed by agents from the
call site (POST /v1/feedback, the MCP feedback tool; app/feedback.py)."""
import sqlalchemy as sa
from alembic import op

revision = "fb1a2b3c4d5e"
down_revision = "b0c1d2e3f4a5"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("feedback_reports"):
        return
    op.create_table(
        "feedback_reports",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("credential", sa.String(), nullable=True),
        sa.Column("surface", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=True),
        sa.Column("expected", sa.Text(), nullable=True),
        sa.Column("actual", sa.Text(), nullable=True),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("capability", sa.String(), nullable=True),
        sa.Column("provider", sa.String(), nullable=True),
        sa.Column("endpoint", sa.String(), nullable=True),
        sa.Column("run_id", sa.String(), nullable=True),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("context", sa.JSON(), nullable=True),
        sa.Column("agent", sa.String(), nullable=True),
        sa.Column("user_agent", sa.String(), nullable=True),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.Column("duplicate_of", sa.String(), nullable=True),
        sa.Column("pr_url", sa.String(), nullable=True),
        sa.Column("triaged_by", sa.String(), nullable=True),
        sa.Column("triaged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_feedback_reports_organization_id"), "feedback_reports", ["organization_id"])
    op.create_index(op.f("ix_feedback_reports_fingerprint"), "feedback_reports", ["fingerprint"])
    op.create_index(op.f("ix_feedback_reports_status"), "feedback_reports", ["status"])


def downgrade():
    op.drop_index(op.f("ix_feedback_reports_status"), table_name="feedback_reports")
    op.drop_index(op.f("ix_feedback_reports_fingerprint"), table_name="feedback_reports")
    op.drop_index(op.f("ix_feedback_reports_organization_id"), table_name="feedback_reports")
    op.drop_table("feedback_reports")
