"""French public data, exposed as raw endpoints only: the company register
search (recherche-entreprises.api.gouv.fr), BODACC legal announcements,
DECP awarded public contracts and BOAMP open tenders."""

ENDPOINTS: dict[str, list[str]] = {}
PRICING: dict[str, dict] = {}
VERIFIED: set[str] = set()


class _Placeholder:
    """No routed capability is served by this provider yet."""

    provider_slug = ""

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return []


class RechercheEntreprisesAdapter(_Placeholder):
    provider_slug = "rechercheentreprises"


class BODACCAdapter(_Placeholder):
    provider_slug = "bodacc"


class DECPAdapter(_Placeholder):
    provider_slug = "decp"


class BOAMPAdapter(_Placeholder):
    provider_slug = "boamp"
