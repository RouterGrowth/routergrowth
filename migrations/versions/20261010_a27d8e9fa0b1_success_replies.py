"""Success desk: the reply to a logged message (feedback, testimonial) and
the owner's company as looked up from the email domain (app/success.py)."""
import sqlalchemy as sa
from alembic import op

revision = "a27d8e9fa0b1"
down_revision = "f16c7d8e9fa0"
branch_labels = None
depends_on = None

COLUMNS = (
    ("success_touches", sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True)),
    ("success_touches", sa.Column("reply", sa.Text(), nullable=True)),
    ("success_touches", sa.Column("quote_ok", sa.Boolean(), nullable=True)),
    ("organizations", sa.Column("company_profile", sa.JSON(), nullable=True)),
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, column in COLUMNS:
        if column.name not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, column)


def downgrade():
    for table, column in reversed(COLUMNS):
        op.drop_column(table, column.name)
