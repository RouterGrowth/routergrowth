"""The model behind RouterGrowth's own chat, billed like any provider: what
Anthropic charges for the turn's tokens, times the workspace's markup."""

from math import ceil

from sqlalchemy.orm import Session

from . import access, billing, pricing
from .errors import err
from .models import ModelUsage, WalletLedgerEntry

LEDGER_TYPE = "model_charge"

RATES = {
    "claude-opus-5-5": (0.0, 0.0, 0.0),
    "claude-opus-5": (0.0, 0.0, 0.0),
    "claude-opus-4-8": (0.0, 0.0, 0.0),
    "claude-sonnet-5-5": (0.0, 0.0, 0.0),
    "claude-sonnet-5": (0.0, 0.0, 0.0),
    "claude-haiku-5-5": (0.0, 0.0, 0.0),
    "claude-haiku-5-5-over-100k": (0.0, 0.0, 0.0),
    "claude-haiku-4-5": (0.0, 0.0, 0.0),
    "claude-fable-5-2": (0.0, 0.0, 0.0),
    "claude-fable-5-1": (0.0, 0.0, 0.0),
    "claude-fable-5": (0.0, 0.0, 0.0),
    "jev-1": (0.0, 0.0, 0.0),
}
UNKNOWN = max(RATES.values())
WRITE_5M, WRITE_1H = 1.25, 2.0
MAX_TOKENS_PER_LINE = 50_000_000


def rate(model: str) -> tuple[float, float, float]:
    key = max((k for k in RATES if model.startswith(k)), key=len, default=None)
    return RATES[key] if key else UNKNOWN


def line_cost_micro(line: dict) -> int:
    """Anthropic's cost for one model's tokens, in micro-dollars, rounded up."""
    p_in, p_out, p_read = rate(str(line.get("model") or ""))
    tokens = {k: int(line.get(k) or 0) for k in
              ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens")}
    if any(v < 0 or v > MAX_TOKENS_PER_LINE for v in tokens.values()):
        raise err("invalid_request", "Token counts must be between 0 and 50,000,000.")
    usd_per_million = (tokens["input_tokens"] * p_in + tokens["output_tokens"] * p_out
                       + tokens["cache_read_tokens"] * p_read
                       + tokens["cache_write_5m_tokens"] * p_in * WRITE_5M
                       + tokens["cache_write_1h_tokens"] * p_in * WRITE_1H)
    return ceil(usd_per_million)


def price(db: Session, organization_id: str, lines: list[dict]) -> tuple[int, int, int]:
    """(Anthropic's cost, what the workspace pays, markup in bps) for these lines."""
    if not lines or len(lines) > 20:
        raise err("invalid_request", "lines must hold 1 to 20 models.")
    cost = sum(line_cost_micro(line) for line in lines)
    markup = pricing.workspace_markup_bps(db, organization_id)
    return cost, ceil(cost * markup / 10_000), markup


def quote(db: Session, organization_id: str, lines: list[dict]) -> dict:
    """What these tokens would cost now, and what the wallet holds. Books nothing."""
    cost, charged, markup = price(db, organization_id, lines)
    wallet = billing.get_or_create_wallet(db, organization_id)
    from . import guards
    return {"cost_micro": cost, "charged_micro": charged, "markup_bps": markup,
            "available_micro": billing.available_micro(wallet),
            "unlimited": billing.unlimited(organization_id),
            "daily_left_micro": guards.daily_left_micro(db, organization_id)}


def _record(db: Session, organization_id: str, reference: str, source: str, user_id: str | None,
            cost: int, charged: int, billed: int) -> None:
    """Note the booking for the admin page (ModelUsage), once per reference. The caller commits."""
    if db.query(ModelUsage.id).filter_by(organization_id=organization_id, reference=reference).first() is None:
        db.add(ModelUsage(organization_id=organization_id, user_id=user_id, source=source, reference=reference,
                          cost_micro=cost, charged_micro=charged, billed_micro=billed))


def charge(db: Session, organization_id: str, reference: str, lines: list[dict], note: str | None = None,
           source: str = "chat", user_id: str | None = None) -> dict:
    """Book one turn. The same reference twice returns the first booking.
    source says what the tokens were for (chat | draft | loop | sequence |
    replies) and user_id who for; left out, it is the person behind the request."""
    if not reference or len(reference) > 200:
        raise err("invalid_request", "reference is required (at most 200 characters).")
    wallet = billing.get_or_create_wallet(db, organization_id)
    ref = f"model:{reference}"
    prior = db.query(WalletLedgerEntry).filter_by(wallet_id=wallet.id, type=LEDGER_TYPE, reference=ref).first()
    if prior is not None:
        return {"reference": reference, "charged_micro": -prior.amount_micro, "uncharged_micro": 0, "duplicate": True}
    cost, charged, markup = price(db, organization_id, lines)
    out = {"reference": reference, "cost_micro": cost, "charged_micro": charged, "uncharged_micro": 0,
           "markup_bps": markup, "duplicate": False}
    if charged <= 0:
        return out
    who = user_id or access.actor(db)
    if billing.unlimited(organization_id):
        out["unlimited"] = True
        _record(db, organization_id, reference, source, who, cost, charged, 0)
        db.commit()
        return out
    wallet = billing._locked(db, wallet.id)
    billed = min(charged, max(billing.available_micro(wallet), 0))
    out["charged_micro"], out["uncharged_micro"] = billed, charged - billed
    _record(db, organization_id, reference, source, who, cost, charged, billed)
    if billed <= 0:
        db.commit()
        return out
    text = note or "RouterGrowth chat: agent model"
    if billed < charged:
        text = f"{text} (${billing.from_micro(charged - billed)} over the balance not billed)"
    billing.debit(db, wallet.id, billed, LEDGER_TYPE, reference=ref, note=text[:200])
    return out
