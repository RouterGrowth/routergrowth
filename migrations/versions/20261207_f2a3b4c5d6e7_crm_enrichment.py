"""CRM contacts: who each sign-up is (app/crm_enrich.py): persona, plan fit, fit score, the looked-up profile."""
import sqlalchemy as sa
from alembic import op

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None

COLUMNS = (
    ("persona", sa.String()),
    ("plan_fit", sa.String()),
    ("fit", sa.Integer()),
    ("score_reason", sa.String()),
    ("enrichment", sa.JSON()),
    ("enriched_at", sa.DateTime(timezone=True)),
)


def upgrade():
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("crm_contacts")}
    for name, kind in COLUMNS:
        if name not in have:
            op.add_column("crm_contacts", sa.Column(name, kind, nullable=True))


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column("crm_contacts", name)
