"""RB2B: website visitor identification, exposed as raw endpoints only."""

CREDIT_USD = 0.0
MISS_BILLED = False

ENDPOINTS: dict[str, list[str]] = {}
PRICING: dict[str, dict] = {}
VERIFIED: set[str] = set()


class RB2BAdapter:
    """Placeholder: no routed capability is served by RB2B yet."""

    provider_slug = "rb2b"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return []
