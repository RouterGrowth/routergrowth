"""What a loop remembers between runs (app/loops.py): its own notes and its user's."""
import sqlalchemy as sa
from alembic import op

revision = "c9d0e1f2a3b4"
down_revision = "b8c9d0e1f2a3"
branch_labels = None
depends_on = None


def upgrade():
    if "memory" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("loops")}:
        op.add_column("loops", sa.Column("memory", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("loops", "memory")
