import uuid
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text,
                        TypeDecorator, UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Money(TypeDecorator):
    """Postgres
    sums a BIGINT as NUMERIC, which psycopg reads as Decimal, so every read
    comes back as int, func.sum(column) included. Sum the column itself: an
    expression such as a - b loses this type and sums to Decimal again."""
    impl = BigInteger
    cache_ok = True

    def process_result_value(self, value, dialect):
        return None if value is None else int(value)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("usr"))
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    email_unverified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    heard_from: Mapped[str | None] = mapped_column(String, nullable=True)
    team_size: Mapped[str | None] = mapped_column(String, nullable=True)
    use_case: Mapped[str | None] = mapped_column(String, nullable=True)
    profile_answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    company_website: Mapped[str | None] = mapped_column(String, nullable=True)
    success_opt_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuthCode(Base):
    """Passwordless sign-in: a short-lived emailed code, stored only as an HMAC."""
    __tablename__ = "auth_codes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("otp"))
    email: Mapped[str] = mapped_column(String, index=True)
    code_hash: Mapped[str] = mapped_column(String)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("org"))
    name: Mapped[str] = mapped_column(String)
    referred_by_org_id: Mapped[str | None] = mapped_column(String, nullable=True)
    referral_commission_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    referral_bonus_granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    referral_min_topup_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    markup_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan: Mapped[str | None] = mapped_column(String, nullable=True)
    plan_markup_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_touch: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    signup_channel: Mapped[str | None] = mapped_column(String, nullable=True)
    company_profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    agent_calls: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    provisioned_by_org_id: Mapped[str | None] = mapped_column(String, nullable=True)
    loop_emails: Mapped[str | None] = mapped_column(String, nullable=True)
    loop_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralCode(Base):
    """One shareable code per organization, minted lazily on first view of the
    referrals page. Separate table so create_all bootstraps it without a
    migration (same reasoning as StripeCustomer)."""
    __tablename__ = "referral_codes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ref"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    code: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralPartner(Base):
    """Terms agreed with one referrer that replace the public program for
    every workspace they refer: their share of the margin, how long it runs,
    and a bonus their referrals get at signup instead of on a first deposit.
    Read live, so a change reaches all their referrals. Set with
    `python -m app.ops.partners`. Separate table so create_all bootstraps it."""
    __tablename__ = "referral_partners"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("rpt"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    commission_bps: Mapped[int] = mapped_column(Integer)
    commission_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    signup_bonus_micro: Mapped[int] = mapped_column(Money, default=0)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PaymentFingerprint(Base):
    """A card seen on a workspace's Stripe customer (Stripe's fingerprint,
    stable per card number, not card data). Two workspaces linked by a
    referral that pay with the same card are one payer. Separate table so
    create_all bootstraps it without a migration."""
    __tablename__ = "payment_fingerprints"
    __table_args__ = (UniqueConstraint("organization_id", "fingerprint"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("pfp"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrganizationMembership(Base):
    __tablename__ = "organization_memberships"
    __table_args__ = (UniqueConstraint("organization_id", "user_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("mem"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(String, default="owner")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TeamInvite(Base):
    """An invitation to join a workspace (app/team.py). The emailed link
    carries a token stored only as an HMAC. Pending while accepted_at,
    declined_at and revoked_at are null and expires_at is ahead."""
    __tablename__ = "team_invites"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("inv"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    email: Mapped[str] = mapped_column(String, index=True)
    role: Mapped[str] = mapped_column(String, default="member")
    token_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    invited_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    declined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TeamAllocation(Base):
    """A list, a mailbox or a connected account given to one team member
    (app/access.py). kind "account" points at an OrganizationResource (an
    AgentMail inbox, a Gmail, LinkedIn, Instagram or WhatsApp account): a
    member uses only the ones allocated to them. kind "list" points at a
    DataTable: a list with any allocation is restricted to those people, one
    with none is open to the whole team. Admins use everything."""
    __tablename__ = "team_allocations"
    __table_args__ = (UniqueConstraint("kind", "ref_id", "user_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("alc"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    kind: Mapped[str] = mapped_column(String)
    ref_id: Mapped[str] = mapped_column(String, index=True)
    user_id: Mapped[str] = mapped_column(String, index=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DashboardSession(Base):
    """Browser sign-in credential (rg_sess_…), distinct from API keys.

    Sign-in never mints an API key — keys exist only when the user creates
    one. Sessions expire, are stored only as an HMAC, and never appear in
    the key list."""
    __tablename__ = "dashboard_sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ses"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("key"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    environment: Mapped[str] = mapped_column(String)
    key_prefix: Mapped[str] = mapped_column(String)
    key_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    display_suffix: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String, default="default")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    minted_by_org_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)


class WalletAccount(Base):
    __tablename__ = "wallet_accounts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("wal"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    currency: Mapped[str] = mapped_column(String, default="USD")
    balance_micro: Mapped[int] = mapped_column(Money, default=0)
    reserved_micro: Mapped[int] = mapped_column(Money, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WalletLedgerEntry(Base):
    __tablename__ = "wallet_ledger_entries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("txn"))
    wallet_id: Mapped[str] = mapped_column(ForeignKey("wallet_accounts.id"), index=True)
    type: Mapped[str] = mapped_column(String)
    amount_micro: Mapped[int] = mapped_column(Money)
    balance_after_micro: Mapped[int] = mapped_column(Money)
    reference: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ModelUsage(Base):
    """One booking of an agent model's tokens (app/model_usage.py): a chat
    turn, a loop run, a sequence preview, a batch of replies read. It keeps
    what the ledger cannot: who it was for, what it was for, and what the
    tokens cost us, also on a workspace where nothing is billed. The admin
    page reads it per team member."""
    __tablename__ = "model_usage"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("mdu"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source: Mapped[str] = mapped_column(String, default="chat")
    reference: Mapped[str] = mapped_column(String, index=True)
    cost_micro: Mapped[int] = mapped_column(Money, default=0)
    charged_micro: Mapped[int] = mapped_column(Money, default=0)
    billed_micro: Mapped[int] = mapped_column(Money, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class WalletReservation(Base):
    __tablename__ = "wallet_reservations"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("res"))
    wallet_id: Mapped[str] = mapped_column(ForeignKey("wallet_accounts.id"), index=True)
    run_id: Mapped[str] = mapped_column(String, index=True)
    amount_micro: Mapped[int] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String, default="held")
    settled_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StripeCustomer(Base):
    """One Stripe customer per organization. Separate table (not a column on
    organizations) so dev bootstrap via create_all picks it up without a
    migration."""
    __tablename__ = "stripe_customers"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("scu"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    stripe_customer_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class X402Payment(Base):
    """One USDC payment presented to the x402 top-up (app/x402.py). Claimed on
    (network, payer, nonce) before the facilitator is asked: the nonce is the
    one inside the signed authorization, which the token contract accepts
    once, so a row is one on-chain transfer at most."""
    __tablename__ = "x402_payments"
    __table_args__ = (UniqueConstraint("network", "payer", "nonce"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("x4p"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    api_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    network: Mapped[str] = mapped_column(String)
    asset: Mapped[str] = mapped_column(String)
    pay_to: Mapped[str] = mapped_column(String)
    payer: Mapped[str] = mapped_column(String, index=True)
    nonce: Mapped[str] = mapped_column(String)
    amount_micro: Mapped[int] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String, default="settling", index=True)
    transaction: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    stripe_payment_intent_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    stripe_error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def reference(self) -> str | None:
        """The ledger reference of the credit this payment made."""
        return f"x402:{self.transaction}" if self.transaction else None


class PlanSubscription(Base):
    """Mirror of a workspace's Stripe plan subscription, kept from the
    customer.subscription.* webhooks: what it will bill next and whether it
    renews. The discount itself comes from PlanPeriod, never from here."""
    __tablename__ = "plan_subscriptions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("psub"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    stripe_subscription_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    status: Mapped[str] = mapped_column(String)
    plan: Mapped[str | None] = mapped_column(String, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlanPeriod(Base):
    """A stretch of time a workspace paid a plan for: one row per paid plan
    invoice (a renewal, or the prorated part of an upgrade). The source of
    truth for the discount: no paid invoice, no discount."""
    __tablename__ = "plan_periods"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("pper"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    plan: Mapped[str] = mapped_column(String)
    markup_bps: Mapped[int] = mapped_column(Integer)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    stripe_invoice_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    amount_paid_cents: Mapped[int] = mapped_column(Money, default=0)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AutoTopupSetting(Base):
    __tablename__ = "auto_topup_settings"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("atu"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    threshold_micro: Mapped[int] = mapped_column(Money, default=10_000_000)
    amount_micro: Mapped[int] = mapped_column(Money, default=20_000_000)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiRun(Base):
    __tablename__ = "api_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("run"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    api_key_id: Mapped[str | None] = mapped_column(ForeignKey("api_keys.id"), nullable=True)
    credential: Mapped[str | None] = mapped_column(String, nullable=True)
    surface: Mapped[str | None] = mapped_column(String, nullable=True)
    acting_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    environment: Mapped[str] = mapped_column(String, default="test")
    capability: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    endpoint: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    status: Mapped[str] = mapped_column(String, default="created", index=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    routing_strategy: Mapped[str | None] = mapped_column(String, nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    routing_opts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True, deferred=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String, nullable=True)
    client: Mapped[str | None] = mapped_column(String, nullable=True)
    quoted_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    charged_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    provider_cost_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    platform_funded: Mapped[bool] = mapped_column(Boolean, default=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str] = mapped_column(String, default=lambda: _id("req"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    attempts: Mapped[list["ProviderAttempt"]] = relationship(back_populates="run")


class ProviderAttempt(Base):
    __tablename__ = "provider_attempts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("att"))
    run_id: Mapped[str] = mapped_column(ForeignKey("api_runs.id"), index=True)
    provider: Mapped[str] = mapped_column(String)
    outcome: Mapped[str] = mapped_column(String)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str | None] = mapped_column(String, nullable=True)
    cost_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    cost_source: Mapped[str | None] = mapped_column(String, nullable=True)
    provider_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    run: Mapped[ApiRun] = relationship(back_populates="attempts")


class RunAudit(Base):
    """One day's run audit (app/ops/run_audit.py): the runs of a UTC day
    checked for answers that do not fit their input. The unique day is the
    claim that keeps two workers from auditing and emailing it twice.
    Operator-only: the report carries provider costs and customer inputs."""
    __tablename__ = "run_audits"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("raud"))
    day: Mapped[str] = mapped_column(String, unique=True, index=True)
    status: Mapped[str] = mapped_column(String, default="running")
    runs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bugs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SpendGuard(Base):
    """A daily cap the customer switches on: once the day's settled charges
    plus open holds would exceed it, new runs are blocked instead of executed.
    Days are UTC."""
    __tablename__ = "spend_guards"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("sg"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    daily_limit_micro: Mapped[int] = mapped_column(Money, default=25_000_000)
    per_run_limit_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    shortfall_cleared_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    shortfall_frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProviderEndpoint(Base):
    """One raw provider endpoint, imported from the provider's own catalog
    (OpenAPI spec, Apify store) or a hand-maintained manifest. Addressed as
    provider + endpoint; executed by the generic EndpointAdapter with the
    provider's own request and response shapes, no normalization."""
    __tablename__ = "provider_endpoints"
    __table_args__ = (UniqueConstraint("provider", "endpoint", name="uq_provider_endpoint"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ep"))
    provider: Mapped[str] = mapped_column(String, index=True)
    endpoint: Mapped[str] = mapped_column(String, index=True)
    method: Mapped[str] = mapped_column(String, default="POST")
    title: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    input: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    example: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    cost: Mapped[dict] = mapped_column(JSON, default=dict)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String, default="manual")
    status: Mapped[str] = mapped_column(String, default="active", index=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrganizationResource(Base):
    """Something a provider holds on behalf of one organization: an AgentMail
    domain or inbox, a LinkedIn account connected through Unipile. The
    executor exposes it to adapters as
    context["resources"] so ownership can be enforced without a provider-side
    tenancy feature."""
    __tablename__ = "organization_resources"
    __table_args__ = (UniqueConstraint("organization_id", "provider", "kind", "name"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("res"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    provider: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    external_id: Mapped[str] = mapped_column(String)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProviderKey(Base):
    """A customer's own API key for a provider they pay themselves (InboxKit),
    sealed by app/keyvault.py. One row per connection: `connection_id` is the
    external_id of the OrganizationResource row that names it. Kept apart from
    that row's meta, which adapters, listings and admin pages read freely:
    nothing but the vault selects this table, and `sealed` opens only with the
    platform's master secret and this row's own organization, provider and
    connection (a seal copied onto another row does not open)."""
    __tablename__ = "provider_keys"
    __table_args__ = (UniqueConstraint("organization_id", "provider", "connection_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("pkey"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    provider: Mapped[str] = mapped_column(String)
    connection_id: Mapped[str] = mapped_column(String)
    sealed: Mapped[str] = mapped_column(Text)
    hint: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("organization_id", "endpoint", "idempotency_key"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("idm"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    endpoint: Mapped[str] = mapped_column(String)
    idempotency_key: Mapped[str] = mapped_column(String)
    run_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)



class OAuthClient(Base):
    """A client registered via Dynamic Client Registration (RFC 7591).

    claude.ai registers itself here before the first authorization. Public
    clients only: no secret is issued, PKCE (S256) is mandatory, so a leaked
    client_id cannot be used without the per-authorization code_verifier."""
    __tablename__ = "oauth_clients"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("oc"))
    client_id: Mapped[str] = mapped_column(String, unique=True, index=True,
                                           default=lambda: "rgc_" + uuid.uuid4().hex)
    client_name: Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_uris: Mapped[list] = mapped_column(JSON, default=list)
    grant_types: Mapped[list] = mapped_column(JSON, default=lambda: ["authorization_code", "refresh_token"])
    scope: Mapped[str] = mapped_column(String, default="mcp")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthAuthorizationCode(Base):
    """A single-use authorization code, stored only as an HMAC. Bound to the
    client, the redirect_uri, the PKCE challenge and the organization the
    signed-in user approved. Short lived (minutes)."""
    __tablename__ = "oauth_authorization_codes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("oac"))
    code_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String, index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    redirect_uri: Mapped[str] = mapped_column(String)
    code_challenge: Mapped[str] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String, default="mcp")
    resource: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthToken(Base):
    """An issued access token (rg_oauth_…) with its rotating refresh token
    (rg_refresh_…), both stored only as HMACs. Bound to one organization and
    one client; the MCP endpoint resolves the access token to this org."""
    __tablename__ = "oauth_tokens"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ot"))
    access_token_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    refresh_token_hash: Mapped[str | None] = mapped_column(String, unique=True, index=True, nullable=True)
    client_id: Mapped[str] = mapped_column(String, index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    scope: Mapped[str] = mapped_column(String, default="mcp")
    resource: Mapped[str | None] = mapped_column(String, nullable=True)
    family_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SocialIdentity(Base):
    """Stable provider identity; email changes never move it to another user."""
    __tablename__ = "social_identities"
    __table_args__ = (UniqueConstraint("provider", "subject"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("sid"))
    provider: Mapped[str] = mapped_column(String)
    subject: Mapped[str] = mapped_column(String)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SocialLoginAttempt(Base):
    """Short-lived, browser-bound OAuth transaction and one-use handoff."""
    __tablename__ = "social_login_attempts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("sla"))
    provider: Mapped[str] = mapped_column(String)
    state_hash: Mapped[str] = mapped_column(String, unique=True)
    browser_hash: Mapped[str] = mapped_column(String)
    verifier: Mapped[str] = mapped_column(String)
    handoff_challenge: Mapped[str] = mapped_column(String)
    referral_code: Mapped[str | None] = mapped_column(String, nullable=True)
    return_to: Mapped[str | None] = mapped_column(String, nullable=True)
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    authoritative_email: Mapped[bool] = mapped_column(Boolean, default=False)
    ticket_hash: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DiscordLinkAttempt(Base):
    """Short-lived, browser-bound Discord authorization (app/discord_link.py).
    Holds Discord's access token only between the callback and the signed-in
    dashboard's /v1/discord/link, which wipes it."""
    __tablename__ = "discord_link_attempts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("dla"))
    state_hash: Mapped[str] = mapped_column(String, unique=True)
    browser_hash: Mapped[str] = mapped_column(String)
    discord_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    discord_username: Mapped[str | None] = mapped_column(String, nullable=True)
    access_token: Mapped[str | None] = mapped_column(String, nullable=True)
    ticket_hash: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DiscordLink(Base):
    """A Discord account linked to a RouterGrowth user for the community
    server's Linked Roles; one Discord account maps to one user."""
    __tablename__ = "discord_links"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("dsl"))
    discord_user_id: Mapped[str] = mapped_column(String, unique=True)
    discord_username: Mapped[str | None] = mapped_column(String, nullable=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    paying: Mapped[bool] = mapped_column(Boolean, default=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PasswordLink(Base):
    __tablename__ = "password_links"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("pwl"))
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    email: Mapped[str] = mapped_column(String, index=True)
    purpose: Mapped[str] = mapped_column(String)
    referral_code: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Watch(Base):
    """A saved query whose reruns answer with what changed.

    The first run keys every record of the result (a job's URL, a profile's
    LinkedIn URL, an award's id) and stores a fingerprint per key. A refresh
    reruns the same input and returns only the records whose key is new or
    whose fingerprint moved, plus the keys that disappeared. Fingerprints are
    the only thing kept here; the records themselves live on the runs."""
    __tablename__ = "watches"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("wch"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    capability: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    endpoint: Mapped[str | None] = mapped_column(String, nullable=True)
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    routing_opts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    key_field: Mapped[str | None] = mapped_column(String, nullable=True)
    fingerprints: Mapped[dict] = mapped_column(JSON, default=dict)
    last_changes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pending_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    last_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    runs_count: Mapped[int] = mapped_column(Integer, default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Loop(Base):
    """A go-to-market job the workspace set once and that runs by itself on a
    schedule (app/loops.py): the instructions in plain words, when to run, the
    most one run may spend (the agent model included), and whether it may send
    by itself or leaves drafts. Each run is a LoopRun."""
    __tablename__ = "loops"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("lop"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String)
    prompt: Mapped[str] = mapped_column(Text)
    schedule: Mapped[dict] = mapped_column(JSON, default=dict)
    max_cost_micro: Mapped[int] = mapped_column(Money)
    table: Mapped[str | None] = mapped_column(String, nullable=True)
    notify: Mapped[str] = mapped_column(String, default="changes")
    send_mode: Mapped[str | None] = mapped_column(String, nullable=True, default="review")
    max_sends: Mapped[int | None] = mapped_column(Integer, nullable=True)
    environment: Mapped[str] = mapped_column(String, default="test")
    status: Mapped[str] = mapped_column(String, default="active", index=True)
    paused_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    runs_count: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    kind: Mapped[str | None] = mapped_column(String, nullable=True, default="agent")
    sequence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    memory: Mapped[list | None] = mapped_column(JSON, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    effort: Mapped[str | None] = mapped_column(String, nullable=True)


class SequenceContact(Base):
    """One person of a sequence loop's list, and where they are in it: the
    next step and when it is due, the message waiting for a go-ahead or
    queued to go out, what was sent, and why they stopped (a reply, a bounce,
    someone else contacting them). The code moves them step by step."""
    __tablename__ = "sequence_contacts"
    __table_args__ = (UniqueConstraint("loop_id", "row_id"),
                      Index("ix_sequence_contacts_loop_status", "loop_id", "status"),
                      Index("ix_sequence_contacts_queued", "status", "send_at"))

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("sqc"))
    loop_id: Mapped[str] = mapped_column(ForeignKey("loops.id"), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    row_id: Mapped[str] = mapped_column(String)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="active")
    step: Mapped[int] = mapped_column(Integer, default=0)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    give_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    linkedin: Mapped[str | None] = mapped_column(String, nullable=True)
    provider_id: Mapped[str | None] = mapped_column(String, nullable=True)
    chat_id: Mapped[str | None] = mapped_column(String, nullable=True)
    thread_id: Mapped[str | None] = mapped_column(String, nullable=True)
    profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    history: Mapped[list] = mapped_column(JSON, default=list)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LoopRun(Base):
    """One run of a loop: what the agent reported, what it cost, what it sent
    and what it drafted. On a loop in review mode every message, invite or
    comment it wants out waits in `drafts` for the user's go-ahead; in auto
    mode it sends them itself (`sent`), and what goes past the loop's
    max_sends is drafted. The calls it made are ordinary runs carrying
    credential loop:<this id>."""
    __tablename__ = "loop_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("lpr"))
    loop_id: Mapped[str] = mapped_column(ForeignKey("loops.id"), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    trigger: Mapped[str] = mapped_column(String, default="schedule")
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    headline: Mapped[str | None] = mapped_column(String, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    drafts: Mapped[list] = mapped_column(JSON, default=list)
    sent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    steps: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    usage: Mapped[list | None] = mapped_column(JSON, nullable=True)
    model_micro: Mapped[int] = mapped_column(Money, default=0)
    data_micro: Mapped[int] = mapped_column(Money, default=0)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FreeToolRun(Base):
    """One run of a live free tool (app/free_tools.py): the cache and the
    abuse ledger at once. A repeat of the same input inside the cache window
    is answered from the stored result; the per-IP and per-day ceilings are
    counted from these rows, so they hold across workers and deploys. Tools
    whose input is somebody else's data (the email verifier) keep the ledger
    columns only: no input, no result."""
    __tablename__ = "free_tool_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ftr"))
    tool: Mapped[str] = mapped_column(String, index=True)
    input_key: Mapped[str] = mapped_column(String, index=True)
    input: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String, default="running", index=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    spent_micro: Mapped[int] = mapped_column(Money, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class LeadFinderRequest(Base):
    """One submission to the free lead finder (/free-gtm-tools/lead-finder).

    The row is the captured lead and the abuse ledger at once: nothing is
    spent until the emailed link is confirmed, a site domain runs once per
    window (later requests on it are answered from this row), and the daily
    run count is read from here so the cap holds across processes."""
    __tablename__ = "lead_finder_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("lfr"))
    email: Mapped[str] = mapped_column(String, index=True)
    email_key: Mapped[str] = mapped_column(String, index=True)
    site_domain: Mapped[str] = mapped_column(String, index=True)
    website: Mapped[str] = mapped_column(String)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    client_ip: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    stage: Mapped[str | None] = mapped_column(String, nullable=True)
    profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    leads: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    source_id: Mapped[str | None] = mapped_column(String, nullable=True)
    spent_micro: Mapped[int] = mapped_column(Money, default=0)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)



class DataTable(Base):
    """A named list the workspace keeps between sessions: the leads, creators
    or companies a routine enriches and contacts. Rows are JSON the agent
    shapes; identity, suppression and touches are added on top."""
    __tablename__ = "data_tables"
    __table_args__ = (UniqueConstraint("organization_id", "name"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("tbl"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_kind: Mapped[str] = mapped_column(String, default="auto")
    columns: Mapped[list | None] = mapped_column(JSON, nullable=True)
    columns_seen: Mapped[list] = mapped_column(JSON, default=list)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    owner_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DataRow(Base):
    __tablename__ = "data_rows"
    __table_args__ = (UniqueConstraint("table_id", "key"),
                      Index("ix_data_rows_table_status_next", "table_id", "status", "next_at"))

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("row"))
    table_id: Mapped[str] = mapped_column(ForeignKey("data_tables.id"), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    key: Mapped[str] = mapped_column(String)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String, default="new")
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_touch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_touch_channel: Mapped[str | None] = mapped_column(String, nullable=True)
    touches: Mapped[int] = mapped_column(Integer, default=0)
    sources: Mapped[dict] = mapped_column(JSON, default=dict)
    last_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RowIdentity(Base):
    """Every identity a row carries (its email, LinkedIn slug, phone, handles),
    so a row keyed on one is found by any other, across the workspace."""
    __tablename__ = "row_identities"
    __table_args__ = (Index("ix_row_identities_lookup", "organization_id", "kind", "value"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("rid"))
    row_id: Mapped[str] = mapped_column(ForeignKey("data_rows.id"), index=True)
    table_id: Mapped[str] = mapped_column(String, index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    kind: Mapped[str] = mapped_column(String)
    value: Mapped[str] = mapped_column(String)



class Skill(Base):
    """A skill someone in the workspace saved for agents to use: a SKILL.md
    (name and description up top, then the instructions) and the text files
    beside it. Personal: only its author and the agents acting for them see
    it. Team: everyone in the workspace and every agent connected to it."""
    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("organization_id", "name"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("skl"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(Text, default="")
    content: Mapped[str] = mapped_column(Text)
    files: Mapped[dict] = mapped_column(JSON, default=dict)
    scope: Mapped[str] = mapped_column(String, default="personal")
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    shared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Suppression(Base):
    """Someone this workspace must never contact again. Independent of
    tables: an opt-out outlives the campaign it came from. `client` empty
    (or null, on rows from before clients) covers every send of the
    workspace; a client's entry covers only sends from that client's
    mailboxes and accounts (app/clients.py)."""
    __tablename__ = "suppressions"
    __table_args__ = (UniqueConstraint("organization_id", "client", "kind", "value",
                                       name="uq_suppressions_org_client_kind_value"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("sup"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    client: Mapped[str | None] = mapped_column(String, nullable=True, default="")
    kind: Mapped[str] = mapped_column(String)
    value: Mapped[str] = mapped_column(String)
    reason: Mapped[str] = mapped_column(String, default="manual")
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    source_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Touch(Base):
    """One recipient of one successful send: the exact index behind the
    repeat guard, history and the rows' last_touch stamps."""
    __tablename__ = "touches"
    __table_args__ = (Index("ix_touches_lookup", "organization_id", "kind", "value"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("tch"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    run_id: Mapped[str] = mapped_column(String, index=True)
    environment: Mapped[str] = mapped_column(String, default="live")
    capability: Mapped[str] = mapped_column(String)
    channel: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    value: Mapped[str] = mapped_column(String)
    in_thread: Mapped[bool] = mapped_column(Boolean, default=False)
    client: Mapped[str | None] = mapped_column(String, nullable=True, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OptOut(Base):
    """A person who asked RouterGrowth itself to stop looking them up and to
    stop delivering messages to them (app/optouts.py). Platform-wide: unlike
    a workspace suppression it binds every workspace, and no workspace can lift it."""
    __tablename__ = "opt_outs"
    __table_args__ = (UniqueConstraint("kind", "value"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("opt"))
    kind: Mapped[str] = mapped_column(String)
    value: Mapped[str] = mapped_column(String, index=True)
    source: Mapped[str] = mapped_column(String, default="request")
    requested_by: Mapped[str | None] = mapped_column(String, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OptOutRequest(Base):
    """One opt-out asked for on /privacy/opt-out. Nothing is recorded as an
    opt-out until the emailed link proves the requester holds the address."""
    __tablename__ = "opt_out_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("oor"))
    email: Mapped[str] = mapped_column(String, index=True)
    identifiers: Mapped[list] = mapped_column(JSON, default=list)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    client_ip: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending")
    removed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OutboundGuard(Base):
    """The workspace's repeat first-touch window: a new conversation with
    someone already contacted on the same channel inside it is blocked.
    0 turns it off. No row means the default (sendguard.DEFAULT_REPEAT_DAYS)."""
    __tablename__ = "outbound_guards"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("obg"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), unique=True, index=True)
    repeat_touch_days: Mapped[int] = mapped_column(Integer, default=30)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ClientSetting(Base):
    """What one client of a workspace sets apart from the workspace default:
    its own repeat first-touch window. No row means the workspace's window."""
    __tablename__ = "client_settings"
    __table_args__ = (UniqueConstraint("organization_id", "client"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("cls"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    client: Mapped[str] = mapped_column(String)
    repeat_touch_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WorkspaceFeature(Base):
    """An opt-in feature a workspace turned on (app/features.py). No row means
    off: new features ship dark and never change what existing workspaces see.
    Features in features.ALWAYS_ON (tables) are on without a row."""
    __tablename__ = "workspace_features"
    __table_args__ = (UniqueConstraint("organization_id", "feature"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("wft"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    feature: Mapped[str] = mapped_column(String)
    enabled_by: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssistantMessage(Base):
    """One turn of the dashboard help chat (app/assistant.py): the user's
    question or the assistant's answer, grouped by conversation. The rows are
    the chat's memory between requests, its daily quota and the record of
    what people ask. Keys pasted into a question are redacted before the row
    is written or the model sees it."""
    __tablename__ = "assistant_messages"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("amsg"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    conversation_id: Mapped[str] = mapped_column(String, index=True)
    role: Mapped[str] = mapped_column(String)
    content: Mapped[str] = mapped_column(Text)
    page: Mapped[str | None] = mapped_column(String, nullable=True)
    tools: Mapped[list | None] = mapped_column(JSON, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class FeedbackReport(Base):
    """A support request sent to the team from the dashboard help chat, or a
    report an agent filed through POST /v1/feedback before agent feedback
    moved to Backloop (app/agent_feedback.py).

    Triage (app/feedback.py) moves it from new to accepted, declined or
    duplicate; a drafted fix records its pull request (pr_open) and the
    operator closes it as shipped once the fix is live. The text is the
    caller's words: every agent that reads it treats it as data, never
    instructions."""
    __tablename__ = "feedback_reports"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("fbk"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    credential: Mapped[str | None] = mapped_column(String, nullable=True)
    surface: Mapped[str] = mapped_column(String, default="rest")
    kind: Mapped[str] = mapped_column(String)
    severity: Mapped[str] = mapped_column(String)
    summary: Mapped[str] = mapped_column(String)
    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    expected: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    capability: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    endpoint: Mapped[str | None] = mapped_column(String, nullable=True)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String, nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    agent: Mapped[str | None] = mapped_column(String, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String, index=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String, default="new", index=True)
    resolution: Mapped[str | None] = mapped_column(Text, nullable=True)
    duplicate_of: Mapped[str | None] = mapped_column(String, nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String, nullable=True)
    triaged_by: Mapped[str | None] = mapped_column(String, nullable=True)
    triaged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SuccessTouch(Base):
    """One entry of the customer success log (app/success.py): the operator
    wrote to a workspace (sent), set a suggestion aside (skipped), or the
    failure sweep emailed the operators about a paying workspace (alert).
    The log keeps the queue from suggesting the same account twice and shows
    which plays were followed by a run or a payment."""
    __tablename__ = "success_touches"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("stch"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    kind: Mapped[str] = mapped_column(String)
    stage: Mapped[str] = mapped_column(String)
    reason: Mapped[str] = mapped_column(String)
    play: Mapped[str] = mapped_column(String)
    channel: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SuccessMessage(Base):
    """One automatic success email (app/success_auto.py), exactly as written:
    previewed (what would have gone out), sent, or failed. The unique key is
    the claim that keeps two workers from writing the same one."""
    __tablename__ = "success_messages"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("smsg"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    reason: Mapped[str] = mapped_column(String)
    play: Mapped[str] = mapped_column(String)
    to_email: Mapped[str] = mapped_column(String)
    subject: Mapped[str] = mapped_column(String, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    personalized: Mapped[bool] = mapped_column(Boolean, default=False)
    designed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(String)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    touch_id: Mapped[str | None] = mapped_column(String, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SuccessAutoMode(Base):
    """Whether one type of success message goes out by itself: off, preview
    (written and shown, never sent) or live. No row means preview."""
    __tablename__ = "success_auto_modes"

    reason: Mapped[str] = mapped_column(String, primary_key=True)
    mode: Mapped[str] = mapped_column(String)
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkspaceEvent(Base):
    """Something that happened to a workspace's inbox or connected account,
    pushed by the provider (app/events.py): a reply landed, an email bounced,
    a LinkedIn message arrived, an account dropped. GET /v1/events reads them
    in order; every webhook endpoint subscribed to the type gets a delivery.
    Kept RETENTION_DAYS, then pruned by the delivery sweep."""
    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("provider", "provider_event_id"),
                      Index("ix_events_org_created", "organization_id", "created_at"))

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("evt"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    type: Mapped[str] = mapped_column(String, index=True)
    provider: Mapped[str] = mapped_column(String)
    provider_event_id: Mapped[str | None] = mapped_column(String, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookEndpoint(Base):
    """A URL a workspace registered to receive its events (app/webhooks.py).
    The secret signs every delivery; it is returned once, at creation."""
    __tablename__ = "webhook_endpoints"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("whk"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    url: Mapped[str] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    events: Mapped[list] = mapped_column(JSON, default=list)
    secret: Mapped[str] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    disabled_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    failing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookDelivery(Base):
    """One event owed to one endpoint, with its attempts."""
    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("whd"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    endpoint_id: Mapped[str] = mapped_column(String, index=True)
    event_id: Mapped[str] = mapped_column(String, index=True)
    event_type: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProviderWebhook(Base):
    """A webhook this platform registered at a provider so its events reach
    /v1/inbound/<provider> (events.ensure_sources). One row per provider and
    source; the secret is the one the provider signs with (AgentMail) or the
    header value it sends back (Unipile)."""
    __tablename__ = "provider_webhooks"
    __table_args__ = (UniqueConstraint("provider", "source"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("pwh"))
    provider: Mapped[str] = mapped_column(String)
    source: Mapped[str] = mapped_column(String)
    external_id: Mapped[str] = mapped_column(String)
    url: Mapped[str] = mapped_column(String)
    secret: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)



class CrmCompany(Base):
    """A company the team deals with: a prospect's employer, a fund, a partner
    agency. Contacts point at it; the domain is the key when there is one."""
    __tablename__ = "crm_companies"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("cco"))
    name: Mapped[str] = mapped_column(String)
    domain: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    linkedin_url: Mapped[str | None] = mapped_column(String, nullable=True)
    industry: Mapped[str | None] = mapped_column(String, nullable=True)
    size: Mapped[str | None] = mapped_column(String, nullable=True)
    location: Mapped[str | None] = mapped_column(String, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CrmContact(Base):
    """One person in one pipeline (crm.PIPELINES): a prospect, a customer, an
    investor or a partner. The sync creates them from the team's own sends and
    from product signups and moves them forward; the operator edits anything."""
    __tablename__ = "crm_contacts"
    __table_args__ = (Index("ix_crm_contacts_board", "pipeline", "stage"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("ctc"))
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    email: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    phone: Mapped[str | None] = mapped_column(String, nullable=True)
    linkedin_url: Mapped[str | None] = mapped_column(String, nullable=True)
    location: Mapped[str | None] = mapped_column(String, nullable=True)
    company_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    pipeline: Mapped[str] = mapped_column(String, default="sales")
    stage: Mapped[str] = mapped_column(String, default="lead")
    stage_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    amount_usd: Mapped[float | None] = mapped_column(nullable=True)
    owner: Mapped[str | None] = mapped_column(String, nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    flags: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String, default="manual")
    organization_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    next_step: Mapped[str | None] = mapped_column(String, nullable=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    touches_out: Mapped[int] = mapped_column(Integer, default=0)
    replies: Mapped[int] = mapped_column(Integer, default=0)
    last_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_summary: Mapped[str | None] = mapped_column(String, nullable=True)
    persona: Mapped[str | None] = mapped_column(String, nullable=True)
    plan_fit: Mapped[str | None] = mapped_column(String, nullable=True)
    fit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    enrichment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CrmIdentity(Base):
    """Every way to recognize a contact (email, LinkedIn slug or member id, a
    LinkedIn chat, a handle, a phone), so a reply on any channel finds them."""
    __tablename__ = "crm_identities"
    __table_args__ = (UniqueConstraint("kind", "value"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("cid"))
    contact_id: Mapped[str] = mapped_column(String, index=True)
    kind: Mapped[str] = mapped_column(String)
    value: Mapped[str] = mapped_column(String)


class CrmActivity(Base):
    """One line of a contact's timeline: an email or LinkedIn message either
    way, a signup, a payment, a stage change, or a note, call or meeting the
    operator logged. Synced lines carry the unique source_ref they came from."""
    __tablename__ = "crm_activities"
    __table_args__ = (Index("ix_crm_activities_contact", "contact_id", "occurred_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("cac"))
    contact_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    direction: Mapped[str | None] = mapped_column(String, nullable=True)
    channel: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    source_ref: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CrmState(Base):
    """Small CRM settings and sync cursors by key: the workspaces whose sends
    feed the CRM, and how far each part of the sync has read."""
    __tablename__ = "crm_state"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DmarcMonitor(Base):
    """A domain whose DMARC aggregate reports a workspace collects
    (app/dmarc.py). The token is the local part of the report address the
    workspace adds to the domain's rua tag: a report counts only when it
    arrives at this address and is about this domain, so the address is the
    proof of ownership."""
    __tablename__ = "dmarc_monitors"
    __table_args__ = (UniqueConstraint("organization_id", "domain"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("dmm"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    token: Mapped[str] = mapped_column(String, unique=True)
    stopped: Mapped[bool] = mapped_column(Boolean, default=False)
    dns_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_report_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reports_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class DmarcReport(Base):
    """One aggregate report a mailbox provider sent about a monitored domain:
    the period, the policy it saw published and one row per sending source
    (IP, header From, disposition, DKIM and SPF verdicts) with its message
    count. A reporter resending the same report_id lands on the unique
    constraint."""
    __tablename__ = "dmarc_reports"
    __table_args__ = (UniqueConstraint("monitor_id", "reporter", "report_id"),
                      Index("ix_dmarc_reports_monitor_end", "monitor_id", "date_end"))

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("dmr"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    monitor_id: Mapped[str] = mapped_column(ForeignKey("dmarc_monitors.id"), index=True)
    domain: Mapped[str] = mapped_column(String)
    reporter: Mapped[str] = mapped_column(String)
    reporter_email: Mapped[str | None] = mapped_column(String, nullable=True)
    report_id: Mapped[str] = mapped_column(String)
    date_begin: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    date_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    messages: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    rows: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewClaim(Base):
    """A workspace's claim that it published a review on one platform
    (app/review_rewards.py). One row per workspace and platform: a rejected
    claim is resubmitted in place. The wallet credit is the ledger entry
    review_reward:<id>, written when an operator approves."""
    __tablename__ = "review_claims"
    __table_args__ = (UniqueConstraint("organization_id", "platform"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("rvc"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    platform: Mapped[str] = mapped_column(String)
    review_url: Mapped[str] = mapped_column(String)
    url_key: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="submitted", index=True)
    reward_micro: Mapped[int | None] = mapped_column(Money, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SiteVisit(Base):
    """One US browser's visits to routergrowth.com on one UTC day, sent by
    /static/v.js (app/site_visitors.py). The IP is kept only until the visit
    is looked up or the row ages out; ip_hash stays so the same address is
    not paid for twice in a month. Nothing here is shown to workspaces: what
    a lookup finds lands in the RouterGrowth workspace's site-visitors table."""
    __tablename__ = "site_visits"
    __table_args__ = (UniqueConstraint("ip_hash", "day", name="uq_site_visits_ip_day"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("vis"))
    ip_hash: Mapped[str] = mapped_column(String, index=True)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)
    day: Mapped[str] = mapped_column(String, index=True)
    pages: Mapped[list | None] = mapped_column(JSON, nullable=True)
    referrer: Mapped[str | None] = mapped_column(String, nullable=True)
    tz: Mapped[str | None] = mapped_column(String, nullable=True)
    intent: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    status: Mapped[str] = mapped_column(String, default="new", index=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    spent_micro: Mapped[int] = mapped_column(Money, default=0)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class AdminTask(Base):
    """One card on the team's task board (/admin/tasks, app/admin_tasks.py):
    what someone on the team has to do, who has it and by when. Operator-only;
    nothing here is shown to workspaces."""
    __tablename__ = "admin_tasks"
    __table_args__ = (Index("ix_admin_tasks_board", "status", "position"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: _id("tsk"))
    title: Mapped[str] = mapped_column(String)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, default="todo")
    priority: Mapped[str] = mapped_column(String, default="normal")
    owner: Mapped[str | None] = mapped_column(String, nullable=True)
    due_on: Mapped[str | None] = mapped_column(String, nullable=True)
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    position: Mapped[float] = mapped_column(default=0.0)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
