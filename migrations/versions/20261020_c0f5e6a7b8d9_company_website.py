"""The company website a personal-mailbox signup gives at onboarding
(dashboard welcome screen, app/onboarding.py)."""
import sqlalchemy as sa
from alembic import op

revision = "c0f5e6a7b8d9"
down_revision = "b9e4d5f6a7c8"
branch_labels = None
depends_on = None


def upgrade():
    if "company_website" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}:
        op.add_column("users", sa.Column("company_website", sa.String(), nullable=True))


def downgrade():
    op.drop_column("users", "company_website")
