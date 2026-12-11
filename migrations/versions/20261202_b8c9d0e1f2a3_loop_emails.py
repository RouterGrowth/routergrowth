"""One email a day about what the agents did (app/loops.py): the workspace's switch and when it
last went out, and on each loop run when the day's email took it."""
import sqlalchemy as sa
from alembic import op

revision = "b8c9d0e1f2a3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None

COLUMNS = (("organizations", "loop_emails", sa.String()),
           ("organizations", "loop_digest_at", sa.DateTime(timezone=True)),
           ("loop_runs", "mailed_at", sa.DateTime(timezone=True)))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, name, kind in COLUMNS:
        if name not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column(name, kind, nullable=True))
            if (table, name) == ("loop_runs", "mailed_at"):
                op.execute("UPDATE loop_runs SET mailed_at = finished_at "
                           "WHERE mailed_at IS NULL AND finished_at IS NOT NULL")


def downgrade():
    for table, name, _ in COLUMNS:
        op.drop_column(table, name)
