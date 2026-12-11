"""Google and GitHub dashboard identities and one-use login transactions."""
from alembic import op
from app.models import SocialIdentity, SocialLoginAttempt, PasswordLink

revision = "a1b2c3d4e5f6"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    PasswordLink.__table__.create(op.get_bind(), checkfirst=True)
    SocialIdentity.__table__.create(op.get_bind(), checkfirst=True)
    SocialLoginAttempt.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    PasswordLink.__table__.drop(op.get_bind(), checkfirst=True)
    SocialLoginAttempt.__table__.drop(op.get_bind(), checkfirst=True)
    SocialIdentity.__table__.drop(op.get_bind(), checkfirst=True)
