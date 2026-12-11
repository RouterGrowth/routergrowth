"""Discord Linked Roles: the OAuth attempts and the linked accounts (app/discord_link.py)."""
import sqlalchemy as sa
from alembic import op

revision = "a4d9e0f1b2c3"
down_revision = "f3c8b9d0e1a2"
branch_labels = None
depends_on = None


def upgrade():
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "discord_link_attempts" not in tables:
        op.create_table(
            "discord_link_attempts",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("state_hash", sa.String(), nullable=False, unique=True),
            sa.Column("browser_hash", sa.String(), nullable=False),
            sa.Column("discord_user_id", sa.String(), nullable=True),
            sa.Column("discord_username", sa.String(), nullable=True),
            sa.Column("access_token", sa.String(), nullable=True),
            sa.Column("ticket_hash", sa.String(), nullable=True, unique=True),
            sa.Column("callback_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "discord_links" not in tables:
        op.create_table(
            "discord_links",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("discord_user_id", sa.String(), nullable=False, unique=True),
            sa.Column("discord_username", sa.String(), nullable=True),
            sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("paying", sa.Boolean(), nullable=False),
            sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_discord_links_user_id", "discord_links", ["user_id"])
        op.create_index("ix_discord_links_organization_id", "discord_links", ["organization_id"])


def downgrade():
    op.drop_table("discord_links")
    op.drop_table("discord_link_attempts")
