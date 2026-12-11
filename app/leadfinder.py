"""Website normalization, shared with sign-up (the hosted free lead finder is not part
of the open-source router)."""


from urllib.parse import urlparse

from .errors import err


TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "co.kr",
    "co.in", "co.za", "co.il", "com.br", "com.mx", "com.ar", "com.co", "com.tr", "com.sg", "com.hk",
    "com.tw", "com.cn", "com.my", "com.ph", "com.ua", "com.pl",
})


SHARED_HOSTS = frozenset({
    "vercel.app", "netlify.app", "github.io", "gitlab.io", "pages.dev", "web.app", "firebaseapp.com",
    "herokuapp.com", "fly.dev", "onrender.com", "webflow.io", "framer.website", "framer.app",
    "notion.site", "carrd.co", "wixsite.com", "squarespace.com", "myshopify.com", "wordpress.com",
    "blogspot.com", "substack.com", "medium.com", "lovable.app", "replit.app", "bubbleapps.io",
    "softr.app", "typedream.app", "super.site", "gumroad.com", "linktr.ee",
})


def base_domain(host: str) -> str:
    """The registrable domain, near enough: every subdomain of a company
    folds into one key, so blog., app. and www. are one site."""
    host = host.lower().strip(".")
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    keep = 3 if ".".join(labels[-2:]) in TWO_LABEL_SUFFIXES else 2
    return ".".join(labels[-keep:])


def normalize_site(website: str) -> tuple[str, str]:
    """(url to read, site domain). Public http(s) hostnames only."""
    raw = (website or "").strip()
    if not raw or len(raw) > 300 or any(c.isspace() for c in raw):
        raise err("invalid_request", "Enter your website, for example acme.com.")
    parsed = urlparse(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or parsed.port or parsed.username or "." not in host:
        raise err("invalid_request", "Enter your website, for example acme.com.")
    labels = host.split(".")
    if host.replace(".", "").isdigit() or ":" in host or not labels[-1].isalpha() \
            or labels[-1] in ("local", "internal", "localhost", "test", "invalid", "example") \
            or not all(label and all(c.isalnum() or c == "-" for c in label) for label in labels):
        raise err("invalid_request", "Enter a public website, for example acme.com.")
    if host.startswith("www."):
        host = host[4:]
    base = base_domain(host)
    if base in SHARED_HOSTS or host in SHARED_HOSTS:
        if base == host:
            raise err("invalid_request", "Enter your own site, not the platform it is hosted on.")
        return f"https://{host}", host
    return f"https://{host}", base
