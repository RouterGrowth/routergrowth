"""Daily run audit reports, one per UTC day (app/ops/run_audit.py)."""
import sqlalchemy as sa
from alembic import op

revision = "b5e0f1a2c3d4"
down_revision = "a4d9e0f1b2c3"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("run_audits"):
        op.create_table(
            "run_audits",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("day", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("runs", sa.Integer(), nullable=True),
            sa.Column("bugs", sa.Integer(), nullable=True),
            sa.Column("report", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_run_audits_day"), "run_audits", ["day"], unique=True)


def downgrade():
    op.drop_index(op.f("ix_run_audits_day"), table_name="run_audits")
    op.drop_table("run_audits")
