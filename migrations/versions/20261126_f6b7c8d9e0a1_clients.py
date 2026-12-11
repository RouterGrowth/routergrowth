"""Clients inside a workspace (app/clients.py): the client on runs, suppression entries and first
touches, a suppression list per client, and a repeat window per client."""
import sqlalchemy as sa
from alembic import op

revision = "f6b7c8d9e0a1"
down_revision = "e5a6b7c8d9f0"
branch_labels = None
depends_on = None

OLD = ["organization_id", "kind", "value"]
NEW = ["organization_id", "client", "kind", "value"]


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "client_settings" not in set(inspector.get_table_names()):
        op.create_table(
            "client_settings",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("client", sa.String(), nullable=False),
            sa.Column("repeat_touch_days", sa.Integer(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("organization_id", "client", name="uq_client_settings_org_client"),
        )
        op.create_index("ix_client_settings_organization_id", "client_settings", ["organization_id"])
    for table in ("api_runs", "suppressions", "touches"):
        if "client" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("client", sa.String(), nullable=True))
    for table in ("suppressions", "touches"):
        op.execute(sa.text(f"UPDATE {table} SET client = '' WHERE client IS NULL"))
    inspector = sa.inspect(bind)
    if "ix_api_runs_org_client" not in {i["name"] for i in inspector.get_indexes("api_runs")}:
        op.create_index("ix_api_runs_org_client", "api_runs", ["organization_id", "client"])
    uniques = inspector.get_unique_constraints("suppressions")
    if not any(u["column_names"] == NEW for u in uniques):
        with op.batch_alter_table("suppressions") as batch:
            for u in uniques:
                if u["column_names"] == OLD and u.get("name"):
                    batch.drop_constraint(u["name"], type_="unique")
            batch.create_unique_constraint("uq_suppressions_org_client_kind_value", NEW)


def downgrade():
    with op.batch_alter_table("suppressions") as batch:
        batch.drop_constraint("uq_suppressions_org_client_kind_value", type_="unique")
        batch.create_unique_constraint("uq_suppressions_org_kind_value", OLD)
    op.drop_index("ix_api_runs_org_client", table_name="api_runs")
    for table in ("touches", "suppressions", "api_runs"):
        op.drop_column(table, "client")
    op.drop_table("client_settings")
