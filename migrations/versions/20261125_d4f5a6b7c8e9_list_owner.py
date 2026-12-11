"""List owner: the person a workspace list (data_tables) is named after."""
import sqlalchemy as sa
from alembic import op

revision = "d4f5a6b7c8e9"
down_revision = "c3e4f5a6b7d8"
branch_labels = None
depends_on = None


def upgrade():
    if "owner_user_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("data_tables")}:
        op.add_column("data_tables", sa.Column("owner_user_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("data_tables", "owner_user_id")
