"""The partner workspace that created a workspace for its own customer (app/partner.py)."""
import sqlalchemy as sa
from alembic import op

revision = "f3c8b9d0e1a2"
down_revision = "e2b7a8c9d0f1"
branch_labels = None
depends_on = None


def upgrade():
    if "provisioned_by_org_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("organizations")}:
        op.add_column("organizations", sa.Column("provisioned_by_org_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("organizations", "provisioned_by_org_id")
