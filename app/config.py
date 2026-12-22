"""Settings, read from the environment or a .env file (.env.example lists the ones that matter)."""


import os
from functools import lru_cache
from pydantic_settings import BaseSettings


DEV_HASH_SECRET = "dev-only-api-key-hash-secret"


class Settings(BaseSettings):
    app_env: str = "development"
    public_web_url: str = "http://localhost:8000"
    public_api_url: str = "http://localhost:8000"
    chat_url: str = ""
    dashboard_door: bool = True
    dashboard_door_domains: str = ""
    app_onboarding_domains: str = "*"
    first_party_oauth_clients: str = ""
    database_url: str = ("sqlite:////tmp/routergrowth.db"
                         if os.environ.get("VERCEL") else "sqlite:///./routergrowth.db")
    redis_url: str = ""
    api_key_hash_secret: str = DEV_HASH_SECRET
    x_pixel_token: str = ""
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_public_key: str = ""
    stripe_automatic_tax: bool = True
    unlimited_org_ids: str = ""
    chat_requires_plan: str = ""
    x402_pay_to: str = ""
    x402_network: str = "eip155:8453"
    x402_facilitator_url: str = "https://api.cdp.coinbase.com/platform/v2/x402"
    cdp_api_key_id: str = ""
    cdp_api_key_secret: str = ""
    x402_record_in_stripe: bool = False
    x402_min_topup_micro: int = 1_000_000
    x402_max_topup_micro: int = 1_000_000_000
    x402_rpc_url: str = ""
    wise_api_token: str = ""
    wise_profile_id: str = ""
    finance_exclude: str = ""
    finance_seed_names: str = ""
    finance_seed_until: str = ""
    finance_own_topups: str = ""
    finance_off_account_monthly: float = 0.0
    resend_api_key: str = ""
    dmarc_report_domain: str = ""
    resend_receiving_api_key: str = ""
    email_from: str = ""
    alerts_from: str = ""
    alerts_reply_to: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_bot_token: str = ""
    dataforseo_login: str = ""
    dataforseo_password: str = ""
    leadmagic_api_key: str = ""
    predictleads_api_key: str = ""
    predictleads_api_token: str = ""
    scrapecreators_api_key: str = ""
    apify_api_token: str = ""
    tomba_api_key: str = ""
    tomba_api_secret: str = ""
    icypeas_api_key: str = ""
    hunter_api_key: str = ""
    findymail_api_key: str = ""
    millionverifier_api_key: str = ""
    exa_api_key: str = ""
    tinyfish_api_key: str = ""
    firecrawl_api_key: str = ""
    fal_key: str = ""
    tikhub_api_key: str = ""
    agentmail_api_key: str = ""
    mailivery_api_key: str = ""
    namecom_username: str = ""
    namecom_token: str = ""
    namecom_sandbox: bool = False
    unipile_dsn: str = ""
    unipile_api_key: str = ""
    composio_api_key: str = ""
    composio_base_url: str = "https://backend.composio.dev/api/v3.1"
    provider_keys_secret: str = ""
    provider_keys_secret_old: str = ""
    inboxkit_base_url: str = "https://api.inboxkit.com"
    postiz_base_url: str = "https://api.postiz.com/public/v1"
    oriane_base_url: str = "https://connect.oriane.xyz/rest"
    supermemory_api_key: str = ""
    apollo_api_key: str = ""
    usajobs_api_key: str = ""
    usajobs_user_agent: str = ""
    france_travail_client_id: str = ""
    france_travail_client_secret: str = ""
    rb2b_api_key: str = ""
    bloomberry_api_key: str = ""
    fundable_api_key: str = ""
    gemini_api_key: str = ""
    typesafe_api_key: str = ""
    enable_live_providers: bool = False
    mock_fallback: bool = False
    promotional_credit_micro: int = 0
    ad_work_email_credit_micro: int = 0
    disposable_signup_credit_micro: int = 0
    signup_credit_days: int = 7
    trial_rate_days: int = 0
    oauth_access_token_ttl_seconds: int = 86_400
    oauth_refresh_token_ttl_seconds: int = 7_776_000
    oauth_authorization_code_ttl_seconds: int = 300
    cost_plus_markup_bps: int = 10_000
    cost_plus_hold_factor_bps: int = 15_000
    referral_bonus_micro: int = 0
    referral_min_topup_micro: int = 0
    referral_commission_bps: int = 0
    referral_commission_days: int = 90
    review_reward_micro: int = 0
    review_url_g2: str = ""
    review_url_capterra: str = ""
    apollo_monthly_credits: int = 0
    apollo_credit_reserve_pct: int = 10
    apollo_cycle_day: int = 1
    raw_unknown_cost_hold_micro: int = 1_000_000
    raw_max_tasks: int = 10
    shortfall_freeze_micro: int = 15_000_000
    admin_emails: str = ""
    admin_read_emails: str = ""
    founder_call_url: str = ""
    success_from_name: str = ""
    success_team_name: str = "RouterGrowth"
    success_team_email: str = "hello@mail.routergrowth.com"
    success_from_email: str = ""
    success_reply_to: str = ""
    success_model: str = "claude-opus-5-5"
    success_daily_cap: int = 30
    success_auto_lookup: bool = True
    success_samples: bool = True
    crm_enrich_auto: bool = True
    crm_enrich_daily: int = 40
    admin_api_key: str = ""
    feedback_triage_key: str = ""
    backloop_url: str = ""
    backloop_ingest_key: str = ""
    mcp_modern_workspaces: str = ""
    trial_minter_orgs: str = ""
    trial_minter_max_credit_micro: int = 0
    trial_minter_max_expiry_days: int = 14
    trial_minter_per_day: int = 10
    partner_provisioner_orgs: str = ""
    partner_max_credit_micro: int = 0
    partner_workspace_markup_bps: int = 0
    partner_return_origins: str = ""
    rate_limits_enabled: bool = True
    max_request_body_bytes: int = 1_000_000
    max_run_body_bytes: int = 8_000_000
    signups_per_ip_per_day: int = 3
    signup_mail_check: bool = True
    anthropic_api_key: str = ""
    lead_finder_api_key: str = ""
    lead_finder_org_id: str = ""
    site_visitors_daily_max: int = 40
    ask_model: str = "claude-haiku-5-5"
    ask_model_calls_per_day: int = 3000
    ask_jev_rerank: bool = False
    lead_finder_model: str = "claude-opus-5"
    lead_finder_daily_runs: int = 25
    lead_finder_run_budget_micro: int = 0
    lead_finder_domain_days: int = 30
    lead_finder_require_domain_match: bool = True
    lead_finder_emails_per_address_per_day: int = 3
    lead_finder_per_ip_per_day: int = 5
    lead_finder_link_hours: int = 48
    free_tools_daily_budget_micro: int = 0
    free_tools_per_ip_per_day: int = 25
    free_tools_cache_days: int = 7
    free_tools_sandbox: bool = False
    assistant_model: str = "claude-haiku-5-5"
    assistant_effort: str = "low"
    assistant_per_hour: int = 20
    assistant_per_day: int = 60
    assistant_global_per_day: int = 500
    loops_workspaces: str = ""
    loop_model: str = "claude-opus-5-5"
    loop_effort: str = "medium"
    sequence_model: str = "claude-haiku-5-5"
    loops_max_active: int = 10
    loop_max_cost_usd: float = 25.0
    fly_api_token: str = ""
    fly_org_slug: str = ""
    fly_apps: str = ""
    sentry_dsn: str = ""

    class Config:
        env_file = ".env"
        extra = "ignore"

    def production_problems(self) -> list[str]:
        """Settings production must not boot with. Empty outside production.

        A missing API_KEY_HASH_SECRET would HMAC every key, session and OAuth
        token with a string that is in the public repository: a silent
        failure without this check."""
        if self.app_env != "production":
            return []
        problems = []
        if not self.api_key_hash_secret or self.api_key_hash_secret == DEV_HASH_SECRET:
            problems.append("API_KEY_HASH_SECRET is unset or still the development default")
        if self.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL points at SQLite; production runs on Postgres")
        return problems

    def production_warnings(self) -> list[str]:
        if self.app_env != "production":
            return []
        out = []
        if len(self.api_key_hash_secret) < 32:
            out.append("API_KEY_HASH_SECRET is shorter than 32 characters; rotate to `openssl rand -hex 32`")
        if not self.sentry_dsn:
            out.append("SENTRY_DSN is unset: unhandled errors are only in the Fly logs")
        if self.provider_keys_secret and len(self.provider_keys_secret) < 32:
            out.append("PROVIDER_KEYS_SECRET is shorter than 32 characters; set it to `openssl rand -base64 48`")
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
