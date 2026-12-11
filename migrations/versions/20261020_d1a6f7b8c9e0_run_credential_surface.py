"""How each run came in: the credential (API key, dashboard session, OAuth
client, internal tool) and the surface (REST, MCP, internal), for the admin
split between the interface and agents."""
import sqlalchemy as sa
from alembic import op

revision = "d1a6f7b8c9e0"
down_revision = "c0f5e6a7b8d9"
branch_labels = None
depends_on = None


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("api_runs")}
    for name in ("credential", "surface"):
        if name not in existing:
            op.add_column("api_runs", sa.Column(name, sa.String(), nullable=True))


def downgrade():
    op.drop_column("api_runs", "surface")
    op.drop_column("api_runs", "credential")
