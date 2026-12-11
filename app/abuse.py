"""Signup abuse controls that do not need state."""

import re
import threading
import time

import dns.exception
import dns.resolver

from .config import get_settings
from .errors import err

THROWAWAY_DOMAINS: frozenset[str] = frozenset({
    "10minutemail.com", "10minutemail.net", "1secmail.com", "1secmail.net", "1secmail.org",
    "33mail.com", "anonbox.net", "burnermail.io", "crazymailing.com", "discard.email",
    "dispostable.com", "emailfake.com", "emailondeck.com", "fakeinbox.com", "fakemail.net",
    "getnada.com", "grr.la", "guerrillamail.biz", "guerrillamail.com", "guerrillamail.de",
    "guerrillamail.net", "guerrillamail.org", "guerrillamailblock.com", "harakirimail.com",
    "inboxkitten.com", "luxusmail.org", "mail-temp.com", "mail.tm", "mailcatch.com",
    "maildrop.cc", "mailinator.com", "mailnesia.com", "mailsac.com", "mailtemp.net",
    "minuteinbox.com", "mintemail.com", "moakt.com", "mohmal.com", "mytemp.email",
    "sharklasers.com", "spam4.me", "spamgourmet.com", "temp-mail.io", "temp-mail.org",
    "tempail.com", "tempmail.com", "tempmail.plus", "tempmailo.com", "tempr.email",
    "throwawaymail.com", "tmail.io", "tmpmail.net", "trashmail.com", "yopmail.com",
    "yopmail.fr", "yopmail.net", "jetable.org", "trashmail.de", "trashmail.net", "mytrashmail.com",
    "guerrillamail.info", "pokemail.net", "dropmail.me", "emltmp.com", "10mail.org", "yomail.info",
    "fakemailgenerator.com", "armyspy.com", "cuvox.de", "dayrep.com", "einrot.com", "fleckens.hu",
    "gustr.com", "jourrapide.com", "rhyta.com", "superrito.com", "teleworm.us",
    "mailinator.net", "mailinator2.com", "binkmail.com", "bobmail.info", "sogetthis.com",
    "suremail.info", "tradermail.info", "zippymail.info", "mailpoof.com", "inboxbear.com",
    "reusable.email", "reusable.sh", "reusable.host",
})

ALIAS_RELAY_DOMAINS: frozenset[str] = frozenset({
    "passmail.com", "passmail.net", "passinbox.com", "passfwd.com",
    "simplelogin.com", "simplelogin.co", "simplelogin.fr", "slmail.me", "aleeas.com", "8alias.com",
    "8shield.net", "dralias.com", "silomails.com", "slmails.com",
    "mozmail.com",
    "duck.com",
    "anonaddy.com", "anonaddy.me",
})

DISPOSABLE_DOMAINS: frozenset[str] = THROWAWAY_DOMAINS | ALIAS_RELAY_DOMAINS


FREE_MAIL: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "yahoo.fr", "yahoo.co.uk", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
    "protonmail.com", "pm.me", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "zoho.com",
    "yandex.com", "yandex.ru", "hey.com", "fastmail.com", "tutanota.com", "tuta.io", "orange.fr",
    "free.fr", "laposte.net", "qq.com", "163.com",
})


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def is_disposable(email: str) -> bool:
    domain = email_domain(email)
    return domain in DISPOSABLE_DOMAINS or any(domain.endswith("." + d) for d in DISPOSABLE_DOMAINS)


def is_throwaway(email: str) -> bool:
    domain = email_domain(email)
    return domain in THROWAWAY_DOMAINS or any(domain.endswith("." + d) for d in THROWAWAY_DOMAINS)


_PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8")
_NO_ANSWER = (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer)
_MAIL_HOSTS_TTL_S = 3600
_mail_hosts_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_mail_hosts_lock = threading.Lock()


def _lookup(resolver: dns.resolver.Resolver, domain: str) -> tuple[str, ...]:
    """The hosts that take the domain's mail: its MX records, or the domain
    itself when it has none but has an address (the implicit MX). Empty when
    DNS says there is neither. Raises on a resolver that cannot tell."""
    try:
        hosts = tuple(str(r.exchange).rstrip(".").lower() for r in resolver.resolve(domain, "MX", lifetime=3.0))
        return tuple(h for h in hosts if h)
    except dns.resolver.NXDOMAIN:
        return ()
    except dns.resolver.NoAnswer:
        pass
    for kind in ("A", "AAAA"):
        try:
            if len(resolver.resolve(domain, kind, lifetime=3.0)) > 0:
                return (domain,)
        except _NO_ANSWER:
            continue
    return ()


def mail_hosts(domain: str) -> tuple[str, ...] | None:
    """Where the domain's mail goes; () when it goes nowhere; None when DNS
    could not tell (a timeout, a resolver down), which must refuse nobody."""
    now = time.monotonic()
    with _mail_hosts_lock:
        hit = _mail_hosts_cache.get(domain)
        if hit is not None and hit[0] > now:
            return hit[1]
    try:
        try:
            hosts = _lookup(dns.resolver.get_default_resolver(), domain)
        except dns.resolver.NoNameservers:
            public = dns.resolver.Resolver(configure=False)
            public.nameservers = list(_PUBLIC_RESOLVERS)
            try:
                hosts = _lookup(public, domain)
            except dns.resolver.NoNameservers:
                hosts = ()
    except dns.exception.DNSException:
        return None
    with _mail_hosts_lock:
        if len(_mail_hosts_cache) > 5000:
            _mail_hosts_cache.clear()
        _mail_hosts_cache[domain] = (now + _MAIL_HOSTS_TTL_S, hosts)
    return hosts


def _is_throwaway_host(host: str) -> bool:
    return host in THROWAWAY_DOMAINS or any(host.endswith("." + d) for d in THROWAWAY_DOMAINS)


_SCRIPTED_LOCAL = re.compile(r"rg[a-z]{1,8}\d{1,4}-[0-9a-f]{6,}")


def is_scripted(email: str) -> bool:
    return _SCRIPTED_LOCAL.fullmatch(email.rsplit("@", 1)[0].strip().lower()) is not None


def refuse_throwaway(email: str) -> None:
    """Called wherever a sign-up would create a new account."""
    refused = err("disposable_email", "Temporary email addresses can't be used to sign up. "
                                      "Use your work or personal email.")
    if is_throwaway(email) or is_scripted(email):
        raise refused
    domain = email_domain(email)
    if not get_settings().signup_mail_check or domain in FREE_MAIL or is_disposable(email):
        return
    hosts = mail_hosts(domain)
    if hosts is None:
        return
    if not hosts:
        raise err("disposable_email", "This email domain can't receive mail. Use your work or personal email.")
    if any(_is_throwaway_host(h) for h in hosts):
        raise refused


def email_key(email: str) -> str:
    """One key per mailbox: +tags dropped, and Gmail's dots, which it ignores."""
    local, domain = email.lower().rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"
