"""The model and effort a loop's agent runs on (app/loops.py): its user's pick, null for the default."""
import sqlalchemy as sa
from alembic import op

revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade():
    there = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("loops")}
    for name in ("model", "effort"):
        if name not in there:
            op.add_column("loops", sa.Column(name, sa.String(), nullable=True))


def downgrade():
    op.drop_column("loops", "effort")
    op.drop_column("loops", "model")
