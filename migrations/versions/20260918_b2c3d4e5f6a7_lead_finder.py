"""Free lead finder requests: the captured email, the abuse ledger, the result."""
from alembic import op
from app.models import LeadFinderRequest

revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade():
    LeadFinderRequest.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    LeadFinderRequest.__table__.drop(op.get_bind(), checkfirst=True)
