"""Bio links and public emails, the same way for every adapter that reads a
social profile: which link is the person's own site (not a link hub, not
another network), the registrable domain behind it, and an email written in
the bio. Shared by the Apify and Unipile adapters so social.profile and
instagram.profile agree on what a domain is."""

import re


def first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def host(url: str) -> str:
    return str(url).lower().split("//")[-1].split("/")[0].split("?")[0] \
        .removeprefix("www.").removeprefix("m.")


def registrable(h: str) -> str:
    """example.com for jobs.example.com; example.co.uk keeps its three labels."""
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


LINK_HUBS = {"linktr.ee", "linktree.com", "beacons.ai", "beacons.page", "lnk.bio", "bio.link",
              "linkin.bio", "later.com", "stan.store", "campsite.bio", "hoo.be", "milkshake.app",
              "msha.ke", "taplink.cc", "taplink.at", "carrd.co", "solo.to", "flow.page", "tap.bio",
              "allmylinks.com", "snipfeed.co", "komi.io", "pillar.io", "direct.me", "bento.me",
              "linkpop.com", "biolinky.co", "lnk.to", "linkme.bio", "shor.by", "bit.ly", "t.co"}
PLATFORM_HOSTS = {"substack.com", "medium.com", "shopmy.us", "notion.site", "notion.so", "patreon.com", "ko-fi.com",
                  "buymeacoffee.com", "gumroad.com", "calendly.com", "cal.com", "typeform.com", "spotify.com", "apple.com",
                  "amazon.com", "amzn.to", "etsy.com", "myshopify.com", "behance.net", "dribbble.com", "pinterest.com",
                  "snapchat.com", "discord.gg", "discord.com", "twitch.tv", "vimeo.com", "soundcloud.com", "bandcamp.com",
                  "github.com", "tumblr.com", "wordpress.com", "blogspot.com", "wixsite.com", "squarespace.com", "webflow.io",
                  "google.com", "forms.gle", "tinyurl.com", "eventbrite.com", "meetup.com", "airbnb.com", "booking.com",
                  "opentable.com", "resy.com", "doordash.com", "ubereats.com", "houzz.com", "yelp.com", "tripadvisor.com",
                  "linkedin.com", "instagram.com", "tiktok.com", "youtube.com", "youtu.be", "facebook.com", "x.com",
                  "twitter.com", "threads.net", "wa.me", "whatsapp.com", "t.me", "telegram.me", "reddit.com", "onlyfans.com"}
_TOKEN = re.compile(r"[^a-z0-9]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def link_values(v) -> list[str]:
    """Flatten the shapes actors use for links: str, {url}, [str|{url|lynx_url|link}]."""
    if not v:
        return []
    if isinstance(v, str):
        return [v.strip()] if v.strip() else []
    if isinstance(v, dict):
        return link_values(first(v, "url", "lynx_url", "link", "href"))
    if isinstance(v, (list, tuple)):
        return [u for item in v for u in link_values(item)]
    return []


def own_domain(url: str) -> str:
    """Registrable domain of a bio link, or "" when it is a link hub or a social host."""
    h = host(url)
    if not h or "." not in h:
        return ""
    reg = registrable(h)
    if reg in LINK_HUBS or h in LINK_HUBS or reg in PLATFORM_HOSTS or h in PLATFORM_HOSTS:
        return ""
    return reg


def company_domain(domain, website="", name="") -> str:
    """`domain` when it is the company's own, "" when it is the host of the
    company's page on someone else's site.

    Providers derive a company's domain from its website field, and a small
    company often fills that field with its LinkedIn page, a booking link or
    a storefront: the domain then reads linkedin.com or calendly.com, and a
    people.search or contact.find on it returns that platform's own staff.
    (2026-11-29: company.search answered linkedin.com and calendly.com for
    two five-person agencies, and its next step passed both on as
    company_domains.) A platform is still a company: LinkedIn keeps
    linkedin.com, when the website is the site itself and not a page on it,
    and the company's name says so."""
    d = host(domain) if domain else ""
    if not d or "." not in d:
        return str(domain or "")
    reg = registrable(d)
    if not (reg in LINK_HUBS or d in LINK_HUBS or reg in PLATFORM_HOSTS or d in PLATFORM_HOSTS):
        return str(domain)
    path = str(website or "").split("//")[-1].split("?")[0].split("#")[0].partition("/")[2]
    named = reg.split(".")[0] in _TOKEN.sub(" ", str(name or "").lower()).split()
    return str(domain) if named and not path.strip("/") else ""


def _tokens(hints) -> set[str]:
    """Name and handle fragments a person's own domain would contain:
    "atelier.nord" and "Atelier Nord" both give ateliernord, atelier, nord."""
    out: set[str] = set()
    for h in hints or ():
        raw = str(h or "").lower().lstrip("@")
        if not raw:
            continue
        joined = _TOKEN.sub("", raw)
        if len(joined) >= 5:
            out.add(joined)
        for word in _TOKEN.split(raw):
            if len(word) >= 5:
                out.add(word)
    return out



def email_in(text: str) -> str:
    """The first email address written in free text, lower-cased, or ""."""
    found = EMAIL_RE.search(text or "")
    return found.group(0).lower() if found else ""


def own_links(raw_links, hints=()) -> dict:
    """website / links / domain from any actor's link shapes, deduped in order.

    domain is the person's own site, chosen conservatively: a link whose
    domain contains their name or handle wins (kellywearstler.com over a
    Substack and a magazine feature); otherwise the only candidate that is
    neither a link hub nor a platform; two or more unrelated candidates and
    no name match means no domain, because guessing feeds contact.find a
    stranger's company. website is that link, else the first link listed."""
    links: list[str] = []
    for v in (raw_links if isinstance(raw_links, (list, tuple)) else [raw_links]):
        links += link_values(v)
    seen: set[str] = set()
    links = [u for u in links if not (u in seen or seen.add(u))]
    out: dict = {}
    if not links:
        return out
    out["website"], out["links"] = links[0], links
    candidates = [(u, own_domain(u)) for u in links if own_domain(u)]
    tokens = _tokens(hints)
    pick = next(((u, d) for u, d in candidates
                 if any(t in _TOKEN.sub("", d.rsplit(".", 1)[0]) for t in tokens)), None)
    if pick is None and len({d for _, d in candidates}) == 1:
        pick = candidates[0]
    if pick:
        out["website"], out["domain"] = pick
    return out
