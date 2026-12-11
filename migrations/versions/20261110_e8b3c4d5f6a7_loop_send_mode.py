"""Loops: the user's choice of who sends (send_mode, max_sends) and what a run sent."""
import sqlalchemy as sa
from alembic import op

revision = "e8b3c4d5f6a7"
down_revision = "d7a2b3c4e5f6"
branch_labels = None
depends_on = None

COLUMNS = (("loops", "send_mode", sa.String()), ("loops", "max_sends", sa.Integer()),
           ("loop_runs", "sent", sa.Integer()))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, name, kind in COLUMNS:
        if name not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column(name, kind, nullable=True))


def downgrade():
    for table, name, _ in reversed(COLUMNS):
        op.drop_column(table, name)
