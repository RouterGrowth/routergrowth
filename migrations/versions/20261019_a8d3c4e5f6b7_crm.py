"""Internal CRM: companies, contacts, their identities, timeline and sync state (app/crm.py)."""
import sqlalchemy as sa
from alembic import op

revision = "a8d3c4e5f6b7"
down_revision = "f7c2d3e4f5a6"
branch_labels = None
depends_on = None


def upgrade():
    existing = sa.inspect(op.get_bind())
    if not existing.has_table("crm_companies"):
        op.create_table(
            "crm_companies",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("domain", sa.String(), nullable=True),
            sa.Column("linkedin_url", sa.String(), nullable=True),
            sa.Column("industry", sa.String(), nullable=True),
            sa.Column("size", sa.String(), nullable=True),
            sa.Column("location", sa.String(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("domain"),
        )
    if not existing.has_table("crm_contacts"):
        op.create_table(
            "crm_contacts",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=True),
            sa.Column("title", sa.String(), nullable=True),
            sa.Column("email", sa.String(), nullable=True),
            sa.Column("phone", sa.String(), nullable=True),
            sa.Column("linkedin_url", sa.String(), nullable=True),
            sa.Column("location", sa.String(), nullable=True),
            sa.Column("company_id", sa.String(), nullable=True),
            sa.Column("pipeline", sa.String(), nullable=False),
            sa.Column("stage", sa.String(), nullable=False),
            sa.Column("stage_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("amount_usd", sa.Float(), nullable=True),
            sa.Column("owner", sa.String(), nullable=True),
            sa.Column("tags", sa.JSON(), nullable=True),
            sa.Column("flags", sa.JSON(), nullable=True),
            sa.Column("source", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), nullable=True),
            sa.Column("next_step", sa.String(), nullable=True),
            sa.Column("next_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("touches_out", sa.Integer(), nullable=False),
            sa.Column("replies", sa.Integer(), nullable=False),
            sa.Column("last_out_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_in_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_summary", sa.String(), nullable=True),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("email", "company_id", "organization_id"):
            op.create_index(op.f(f"ix_crm_contacts_{col}"), "crm_contacts", [col])
        op.create_index("ix_crm_contacts_board", "crm_contacts", ["pipeline", "stage"])
    if not existing.has_table("crm_identities"):
        op.create_table(
            "crm_identities",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("contact_id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("value", sa.String(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("kind", "value"),
        )
        op.create_index(op.f("ix_crm_identities_contact_id"), "crm_identities", ["contact_id"])
    if not existing.has_table("crm_activities"):
        op.create_table(
            "crm_activities",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("contact_id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("direction", sa.String(), nullable=True),
            sa.Column("channel", sa.String(), nullable=True),
            sa.Column("title", sa.String(), nullable=True),
            sa.Column("body", sa.Text(), nullable=True),
            sa.Column("meta", sa.JSON(), nullable=True),
            sa.Column("source_ref", sa.String(), nullable=True),
            sa.Column("created_by", sa.String(), nullable=True),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("source_ref"),
        )
        op.create_index(op.f("ix_crm_activities_occurred_at"), "crm_activities", ["occurred_at"])
        op.create_index("ix_crm_activities_contact", "crm_activities", ["contact_id", "occurred_at"])
    if not existing.has_table("crm_state"):
        op.create_table(
            "crm_state",
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("value", sa.JSON(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )


def downgrade():
    for name in ("crm_state", "crm_activities", "crm_identities", "crm_contacts", "crm_companies"):
        op.drop_table(name)
