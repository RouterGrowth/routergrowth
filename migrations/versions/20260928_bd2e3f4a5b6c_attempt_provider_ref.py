"""Provider attempts keep the provider's own id for the call (an Apify run id),
so app.apify_costs can read the run's final bill after it settled."""
import sqlalchemy as sa
from alembic import op

revision = "bd2e3f4a5b6c"
down_revision = "ac1d2e3f4a5b"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("provider_attempts")}
    if "provider_ref" not in columns:
        op.add_column("provider_attempts", sa.Column("provider_ref", sa.String(), nullable=True))


def downgrade():
    op.drop_column("provider_attempts", "provider_ref")
