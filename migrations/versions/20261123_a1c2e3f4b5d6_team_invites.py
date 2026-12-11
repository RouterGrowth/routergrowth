"""Team access: invitations to a workspace, and who created each API key (app/team.py)."""
import sqlalchemy as sa
from alembic import op

revision = "a1c2e3f4b5d6"
down_revision = "f9c4d5e6a7b8"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "team_invites" not in set(inspector.get_table_names()):
        op.create_table(
            "team_invites",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("email", sa.String(), nullable=False),
            sa.Column("role", sa.String(), nullable=False),
            sa.Column("token_hash", sa.String(), nullable=False),
            sa.Column("invited_by_user_id", sa.String(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("declined_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_team_invites_organization_id", "team_invites", ["organization_id"])
        op.create_index("ix_team_invites_email", "team_invites", ["email"])
        op.create_index("ix_team_invites_token_hash", "team_invites", ["token_hash"], unique=True)
    if "created_by_user_id" not in {c["name"] for c in inspector.get_columns("api_keys")}:
        op.add_column("api_keys", sa.Column("created_by_user_id", sa.String(), nullable=True))


def downgrade():
    op.drop_column("api_keys", "created_by_user_id")
    op.drop_table("team_invites")
