"""Onboarding answers on the user: role, team size, use case and how they
heard about us
(dashboard welcome screen, app/onboarding.py)."""
import sqlalchemy as sa
from alembic import op

revision = "df4a5b6c7d8e"
down_revision = "ce3f4a5b6c7d"
branch_labels = None
depends_on = None

COLUMNS = [("role", sa.String()), ("heard_from", sa.String()),
           ("team_size", sa.String()), ("use_case", sa.String()),
           ("profile_answered_at", sa.DateTime(timezone=True))]


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}
    for name, type_ in COLUMNS:
        if name not in existing:
            op.add_column("users", sa.Column(name, type_, nullable=True))


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column("users", name)
