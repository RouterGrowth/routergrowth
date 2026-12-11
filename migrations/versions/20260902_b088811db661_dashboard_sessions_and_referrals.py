"""dashboard sessions and referrals"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b088811db661'
down_revision: Union[str, None] = '00bdab7cc975'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('dashboard_sessions',
    sa.Column('id', sa.String(), nullable=False),
    sa.Column('user_id', sa.String(), nullable=False),
    sa.Column('organization_id', sa.String(), nullable=False),
    sa.Column('token_hash', sa.String(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_dashboard_sessions_organization_id'), 'dashboard_sessions', ['organization_id'], unique=False)
    op.create_index(op.f('ix_dashboard_sessions_token_hash'), 'dashboard_sessions', ['token_hash'], unique=True)
    op.create_index(op.f('ix_dashboard_sessions_user_id'), 'dashboard_sessions', ['user_id'], unique=False)
    op.create_table('referral_codes',
    sa.Column('id', sa.String(), nullable=False),
    sa.Column('organization_id', sa.String(), nullable=False),
    sa.Column('code', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_referral_codes_code'), 'referral_codes', ['code'], unique=True)
    op.create_index(op.f('ix_referral_codes_organization_id'), 'referral_codes', ['organization_id'], unique=True)
    op.add_column('organizations', sa.Column('referred_by_org_id', sa.String(), nullable=True))
    op.add_column('organizations', sa.Column('referral_commission_until', sa.DateTime(timezone=True), nullable=True))
    op.add_column('organizations', sa.Column('referral_bonus_granted_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('organizations', 'referral_bonus_granted_at')
    op.drop_column('organizations', 'referral_commission_until')
    op.drop_column('organizations', 'referred_by_org_id')
    op.drop_index(op.f('ix_referral_codes_organization_id'), table_name='referral_codes')
    op.drop_index(op.f('ix_referral_codes_code'), table_name='referral_codes')
    op.drop_table('referral_codes')
    op.drop_index(op.f('ix_dashboard_sessions_user_id'), table_name='dashboard_sessions')
    op.drop_index(op.f('ix_dashboard_sessions_token_hash'), table_name='dashboard_sessions')
    op.drop_index(op.f('ix_dashboard_sessions_organization_id'), table_name='dashboard_sessions')
    op.drop_table('dashboard_sessions')
