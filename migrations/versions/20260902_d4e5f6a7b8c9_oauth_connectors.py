"""OAuth 2.1 authorization server for MCP connectors (claude.ai and friends)"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'd4e5f6a7b8c9'
down_revision: Union[str, None] = 'c1d2e3f4a5b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("oauth_clients"):
        op.create_table(
            "oauth_clients",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("client_id", sa.String(), nullable=False, unique=True),
            sa.Column("client_name", sa.String(), nullable=True),
            sa.Column("redirect_uris", sa.JSON(), nullable=True),
            sa.Column("grant_types", sa.JSON(), nullable=True),
            sa.Column("scope", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_oauth_clients_client_id", "oauth_clients", ["client_id"])

    if not insp.has_table("oauth_authorization_codes"):
        op.create_table(
            "oauth_authorization_codes",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("code_hash", sa.String(), nullable=False, unique=True),
            sa.Column("client_id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("redirect_uri", sa.String(), nullable=False),
            sa.Column("code_challenge", sa.String(), nullable=False),
            sa.Column("scope", sa.String(), nullable=True),
            sa.Column("resource", sa.String(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_oauth_codes_hash", "oauth_authorization_codes", ["code_hash"])
        op.create_index("ix_oauth_codes_org", "oauth_authorization_codes", ["organization_id"])

    if not insp.has_table("oauth_tokens"):
        op.create_table(
            "oauth_tokens",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("access_token_hash", sa.String(), nullable=False, unique=True),
            sa.Column("refresh_token_hash", sa.String(), nullable=True, unique=True),
            sa.Column("client_id", sa.String(), nullable=False),
            sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("scope", sa.String(), nullable=True),
            sa.Column("resource", sa.String(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_oauth_tokens_access", "oauth_tokens", ["access_token_hash"])
        op.create_index("ix_oauth_tokens_refresh", "oauth_tokens", ["refresh_token_hash"])
        op.create_index("ix_oauth_tokens_org", "oauth_tokens", ["organization_id"])


def downgrade() -> None:
    for table in ("oauth_tokens", "oauth_authorization_codes", "oauth_clients"):
        op.drop_table(table)
