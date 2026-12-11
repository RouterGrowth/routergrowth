"""Customer-supplied provider keys (app/keyvault.py): one sealed API key per connection."""
import sqlalchemy as sa
from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade():
    if "provider_keys" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "provider_keys",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("connection_id", sa.String(), nullable=False),
        sa.Column("sealed", sa.Text(), nullable=False),
        sa.Column("hint", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "provider", "connection_id"),
    )
    op.create_index("ix_provider_keys_organization_id", "provider_keys", ["organization_id"])


def downgrade():
    op.drop_index("ix_provider_keys_organization_id", table_name="provider_keys")
    op.drop_table("provider_keys")
