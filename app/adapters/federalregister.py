"""Federal Register: the daily journal of the US government, exposed as raw endpoints only."""

ENDPOINTS: dict[str, list[str]] = {}
PRICING: dict[str, dict] = {}
VERIFIED: set[str] = set()


class FederalRegisterAdapter:
    """Placeholder: no routed capability is served by Federal Register yet."""

    provider_slug = "federalregister"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return []
