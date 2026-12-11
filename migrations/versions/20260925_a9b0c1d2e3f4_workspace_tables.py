"""Workspace tables: named lists of rows with their identities, the
suppression list, the touches index and the repeat-touch window
(app/tables.py, app/sendguard.py), behind a per-workspace feature flag
(workspace_features, app/features.py), off by default."""
import sqlalchemy as sa
from alembic import op

revision = "a9b0c1d2e3f4"
down_revision = "f8a9b0c1d2e3"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("data_tables"):
        op.create_table(
            "data_tables",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("title", sa.String(), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("key_kind", sa.String(), nullable=False),
            sa.Column("columns", sa.JSON(), nullable=True),
            sa.Column("columns_seen", sa.JSON(), nullable=False),
            sa.Column("row_count", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "name"),
        )
        op.create_index(op.f("ix_data_tables_organization_id"), "data_tables", ["organization_id"], unique=False)
    if not inspector.has_table("data_rows"):
        op.create_table(
            "data_rows",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("table_id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("next_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_touch_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_touch_channel", sa.String(), nullable=True),
            sa.Column("touches", sa.Integer(), nullable=False),
            sa.Column("sources", sa.JSON(), nullable=False),
            sa.Column("last_run_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.ForeignKeyConstraint(["table_id"], ["data_tables.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("table_id", "key"),
        )
        op.create_index(op.f("ix_data_rows_table_id"), "data_rows", ["table_id"], unique=False)
        op.create_index(op.f("ix_data_rows_organization_id"), "data_rows", ["organization_id"], unique=False)
        op.create_index("ix_data_rows_table_status_next", "data_rows", ["table_id", "status", "next_at"], unique=False)
    if not inspector.has_table("row_identities"):
        op.create_table(
            "row_identities",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("row_id", sa.String(), nullable=False),
            sa.Column("table_id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.ForeignKeyConstraint(["row_id"], ["data_rows.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_row_identities_row_id"), "row_identities", ["row_id"], unique=False)
        op.create_index(op.f("ix_row_identities_table_id"), "row_identities", ["table_id"], unique=False)
        op.create_index("ix_row_identities_lookup", "row_identities", ["organization_id", "kind", "value"], unique=False)
    if not inspector.has_table("suppressions"):
        op.create_table(
            "suppressions",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("note", sa.String(), nullable=True),
            sa.Column("source_run_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "kind", "value"),
        )
        op.create_index(op.f("ix_suppressions_organization_id"), "suppressions", ["organization_id"], unique=False)
    if not inspector.has_table("touches"):
        op.create_table(
            "touches",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=False),
            sa.Column("environment", sa.String(), nullable=False),
            sa.Column("capability", sa.String(), nullable=False),
            sa.Column("channel", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.Column("in_thread", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_touches_run_id"), "touches", ["run_id"], unique=False)
        op.create_index("ix_touches_lookup", "touches", ["organization_id", "kind", "value"], unique=False)
    if not inspector.has_table("workspace_features"):
        op.create_table(
            "workspace_features",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("feature", sa.String(), nullable=False),
            sa.Column("enabled_by", sa.String(), nullable=True),
            sa.Column("enabled_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "feature"),
        )
        op.create_index(op.f("ix_workspace_features_organization_id"), "workspace_features",
                        ["organization_id"], unique=False)
    if not inspector.has_table("outbound_guards"):
        op.create_table(
            "outbound_guards",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=False),
            sa.Column("repeat_touch_days", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_outbound_guards_organization_id"), "outbound_guards", ["organization_id"], unique=True)


def downgrade():
    for table in ("workspace_features", "outbound_guards", "touches", "suppressions", "row_identities", "data_rows",
                  "data_tables"):
        op.drop_table(table)
