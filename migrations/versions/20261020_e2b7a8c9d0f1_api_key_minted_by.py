"""The partner workspace that minted an API key into a provisioned workspace (app/partner.py)."""
import sqlalchemy as sa
from alembic import op

revision = "e2b7a8c9d0f1"
down_revision = "d1a6f7b8c9e0"
branch_labels = None
depends_on = None


def upgrade():
    if "minted_by_org_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("api_keys")}:
        op.add_column("api_keys", sa.Column("minted_by_org_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("api_keys", "minted_by_org_id")
