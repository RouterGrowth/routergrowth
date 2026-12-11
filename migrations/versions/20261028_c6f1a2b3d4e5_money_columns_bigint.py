"""Money columns to BIGINT (models.Money). As 32-bit integers they stopped at
2,147,483,647 microdollars ($2,147.48): a balance, a ledger entry or a hold
past it failed on Postgres with "integer out of range", inside the Stripe
webhook after the card was charged. SQLite stores 64-bit integers whatever
the declared type, so it needs nothing."""
from alembic import op

revision = "c6f1a2b3d4e5"
down_revision = "b5e0f1a2c3d4"
branch_labels = None
depends_on = None

COLUMNS = {
    "api_runs": ["quoted_micro", "charged_micro", "provider_cost_micro"],
    "provider_attempts": ["cost_micro"],
    "wallet_reservations": ["amount_micro", "settled_micro"],
    "wallet_ledger_entries": ["amount_micro", "balance_after_micro"],
    "wallet_accounts": ["balance_micro", "reserved_micro"],
    "x402_payments": ["amount_micro"],
    "auto_topup_settings": ["threshold_micro", "amount_micro"],
    "plan_periods": ["amount_paid_cents"],
    "spend_guards": ["daily_limit_micro", "per_run_limit_micro"],
    "organizations": ["referral_min_topup_micro"],
    "referral_partners": ["signup_bonus_micro"],
    "free_tool_runs": ["spent_micro"],
    "lead_finder_requests": ["spent_micro"],
}


def _retype(sql_type: str) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table, columns in COLUMNS.items():
        op.execute(f"ALTER TABLE {table} " + ", ".join(f"ALTER COLUMN {c} TYPE {sql_type}" for c in columns))


def upgrade():
    _retype("BIGINT")


def downgrade():
    _retype("INTEGER")
