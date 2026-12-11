"""Team allocations: lists, mailboxes and connected accounts given to members,
and the person each run and loop acts for (app/access.py)."""
import sqlalchemy as sa
from alembic import op

revision = "c3e4f5a6b7d8"
down_revision = "b2d3e4f5a6c7"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "team_allocations" not in set(inspector.get_table_names()):
        op.create_table(
            "team_allocations",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("ref_id", sa.String(), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("created_by_user_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("kind", "ref_id", "user_id"),
        )
        op.create_index("ix_team_allocations_organization_id", "team_allocations", ["organization_id"])
        op.create_index("ix_team_allocations_ref_id", "team_allocations", ["ref_id"])
        op.create_index("ix_team_allocations_user_id", "team_allocations", ["user_id"])
    if "acting_user_id" not in {c["name"] for c in inspector.get_columns("api_runs")}:
        op.add_column("api_runs", sa.Column("acting_user_id", sa.String(), nullable=True))
    for table in ("loops", "watches"):
        if "created_by_user_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("created_by_user_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("watches", "created_by_user_id")
    op.drop_column("loops", "created_by_user_id")
    op.drop_column("api_runs", "acting_user_id")
    op.drop_table("team_allocations")
