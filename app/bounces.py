"""What mail from a delivery system means: a bounce, or someone's
out-of-office passed along."""

from __future__ import annotations

import re

_DAEMON = re.compile(r"(^|[<\s\"'])(mailer-daemon|mail-daemon|postmaster|mail\.delivery\.subsystem)@", re.I)
AUTO_REPLY = re.compile(r"(out of (the )?office|automatic reply|auto[- ]?reply|autoreply|abwesenheit|"
                        r"r[ée]ponse automatique|absen[ct]e|on (parental |maternity |paternity )?leave|vacation)",
                        re.I)
_FAILURE = re.compile(r"(undeliver|delivery (status notification|has failed|failure|incomplete)|"
                      r"mail delivery (failed|subsystem)|returned mail|failure notice|could not be delivered|"
                      r"address (not found|rejected)|user unknown|no such user|does not exist|mailbox unavailable|"
                      r"recipient (address )?rejected|\b[45]\.\d{1,3}\.\d{1,3}\b)", re.I)
_QUOTED = re.compile(r"\b(re|fwd?|aw|tr|sv)\s*:", re.I)
SOFT_TYPES = ("transient", "temporary", "soft")
OPENING = 600


def from_mail_system(sender) -> bool:
    return bool(_DAEMON.search(str(sender or "").strip()))


def _own_subject(subject) -> str:
    return _QUOTED.split(str(subject or ""), maxsplit=1)[0]


def is_auto_reply(sender, subject, text=None) -> bool:
    """An out-of-office or other automatic answer. From a person it is read on
    the subject alone (a reply that mentions a vacation is still a reply); from
    a mail system the opening lines count too, and a delivery failure never is one."""
    if not from_mail_system(sender):
        return bool(AUTO_REPLY.search(str(subject or "")))
    own = _own_subject(subject)
    opening = str(text or "")[:OPENING]
    if _FAILURE.search(own) or _FAILURE.search(opening):
        return False
    return bool(AUTO_REPLY.search(own) or AUTO_REPLY.search(opening))


def is_soft_bounce(data) -> bool:
    """A bounce event the provider typed as temporary (SES: Transient), which is
    also how an auto-reply relayed by SES arrives."""
    d = data if isinstance(data, dict) else {}
    kind = str(d.get("type") or "").lower()
    return any(w in kind for w in SOFT_TYPES)
