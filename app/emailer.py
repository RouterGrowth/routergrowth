"""Transactional email via Resend. Configured with RESEND_API_KEY and
EMAIL_FROM (an address on a domain verified in the Resend dashboard).
Unconfigured environments raise a clear error; callers decide the fallback."""

import httpx

from .config import get_settings
from .errors import err


def send_signin_code(email: str, code: str) -> None:
    _send_code(email, code, "sign-in")


def send_verification_email(email: str, code: str) -> None:
    _send_code(email, code, "verification")


def _send_code(email: str, code: str, kind: str) -> None:
    settings = get_settings()
    if not settings.resend_api_key:
        raise err("email_not_configured",
                  "Email sign-in is not enabled yet on this environment.")
    sender = settings.email_from or "RouterGrowth <hello@routergrowth.com>"
    body = (
        f"Your RouterGrowth {kind} code is: {code}\n\n"
        "It expires in 10 minutes and works once.\n"
        "If you didn't request this, you can ignore this email; nothing happens without the code.\n\n"
        "RouterGrowth · the OpenRouter for GTM\n"
        "https://www.routergrowth.com"
    )
    r = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {settings.resend_api_key}"},
        json={"from": sender, "to": [email],
              "subject": f"{code} is your RouterGrowth {kind} code",
              "text": body},
        timeout=15,
    )
    if r.status_code >= 400:
        raise err("email_send_failed",
                  "The sign-in email could not be sent. Try again in a minute.")


def send_password_link(email: str, url: str, signup: bool = False) -> None:
    settings = get_settings()
    if not settings.resend_api_key:
        raise err("email_not_configured", "Account emails are temporarily unavailable. Please try again later.")
    action = "Create your RouterGrowth account" if signup else "Reset your RouterGrowth password"
    try:
        r = httpx.post("https://api.resend.com/emails",
                       headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                       json={"from": settings.email_from or "RouterGrowth <hello@routergrowth.com>",
                             "to": [email], "subject": action,
                             "text": f"{action}\n\nOpen this link to choose your password:\n{url}\n\n"
                                     "This link expires in 30 minutes and works once.\n"
                                     "If you didn’t request this, ignore this email. Your account has not changed."},
                       timeout=15)
        r.raise_for_status()
    except httpx.HTTPError:
        raise err("email_send_failed", "We couldn’t send the email. Please try again in a minute.")


def _send(to: str, subject: str, text: str, reply_to: str | None = None, sender: str | None = None) -> None:
    settings = get_settings()
    if not settings.resend_api_key:
        raise err("email_not_configured", "Email is not enabled on this environment.")
    payload = {"from": sender or settings.email_from or "RouterGrowth <hello@routergrowth.com>",
               "to": [to], "subject": subject, "text": text}
    if reply_to:
        payload["reply_to"] = reply_to
    try:
        r = httpx.post("https://api.resend.com/emails",
                       headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                       json=payload,
                       timeout=15)
        r.raise_for_status()
    except httpx.HTTPError:
        raise err("email_send_failed", "We couldn’t send the email. Please try again in a minute.")


def send_team_invite(email: str, inviter: str, workspace: str, role: str, url: str, days: int) -> None:
    """An invitation to join a workspace (app/team.py). The workspace name is
    the customer's own text, so it only ever appears quoted, never as a link."""
    name = " ".join((workspace or "").split())[:120] or "a workspace"
    article = "an" if role == "admin" else "a"
    _send(email, f"{inviter} invited you to {name} on RouterGrowth",
          f"{inviter} invited you to join the workspace \"{name}\" on RouterGrowth as {article} {role}.\n\n"
          "RouterGrowth is one API for GTM data and actions: your team shares one wallet and pays per call.\n\n"
          f"Join the workspace:\n{url}\n\n"
          f"The link works once and expires in {days} days. If you don't know {inviter}, ignore this email: "
          "nothing happens without the link.\n\n"
          "RouterGrowth\nhttps://www.routergrowth.com")


def send_operator_notice(email: str, subject: str, text: str) -> None:
    """An internal notice to an operator's own address (app/success.py)."""
    _send(email, subject, text)


def send_team_request(to: str, subject: str, text: str, reply_to: str | None = None) -> None:
    """A request a person made in the app, to the team's own inbox
    (app/app_requests.py). Replying answers the person."""
    _send(to, subject, text, reply_to=reply_to)


def send_loop_digest(email: str, subject: str, text: str) -> None:
    """The day's email about what the agents did (app/loops.py), to the workspace's owner. It
    leaves from the alerts address, not the one sign-in codes come from."""
    settings = get_settings()
    _send(email, subject, text, reply_to=settings.alerts_reply_to or None, sender=settings.alerts_from or None)


def send_personal(to: str, subject: str, text: str, from_name: str, from_email: str | None = None,
                  reply_to: str | None = None, headers: dict | None = None, html: str | None = None) -> None:
    """An email in a person's name (the success desk's automatic messages):
    their name on the From line, replies to their own mailbox. text is
    always sent; html, when given, is the same message dressed."""
    settings = get_settings()
    if not settings.resend_api_key:
        raise err("email_not_configured", "Email is not enabled on this environment.")
    sender = settings.email_from or "RouterGrowth <hello@routergrowth.com>"
    address = from_email or (sender[sender.index("<") + 1:sender.index(">")] if "<" in sender else sender)
    payload = {"from": f"{from_name} <{address}>", "to": [to], "subject": subject, "text": text}
    if reply_to:
        payload["reply_to"] = reply_to
    if headers:
        payload["headers"] = headers
    if html:
        payload["html"] = html
    try:
        r = httpx.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                       json=payload, timeout=15)
        r.raise_for_status()
    except httpx.HTTPError:
        raise err("email_send_failed", "We couldn’t send the email. Please try again in a minute.")


def send_lead_finder_link(email: str, site_domain: str, url: str, hours: int) -> None:
    _send(email, f"Your 5 leads for {site_domain}: confirm to start",
          f"You asked RouterGrowth to find 5 high-intent leads for {site_domain}.\n\n"
          f"Open this link to start the search and see the result:\n{url}\n\n"
          f"It takes two to three minutes and the link works for {hours} hours.\n"
          "If you didn't request this, ignore this email; nothing runs without the link.\n\n"
          "RouterGrowth · the OpenRouter for GTM\n"
          "https://www.routergrowth.com")


def send_setup_link(email: str, url: str, command: str, claude_url: str, chatgpt_url: str) -> None:
    """The ad pages' "email me the setup" form: the link to open on a computer."""
    _send(email, "Your RouterGrowth setup link",
          "Here is the link you asked for on your phone. Open it on the computer where your agent runs.\n\n"
          "1. Sign up and get up to $5 free credit, no card:\n"
          f"{url}\n\n"
          "2. Connect your agent. In Claude Code, Cursor or Codex, paste:\n"
          f"{command}\n\n"
          "Or add RouterGrowth to Claude:\n"
          f"{claude_url}\n\n"
          "Or to ChatGPT:\n"
          f"{chatgpt_url}\n\n"
          "Then give your agent a GTM job, for example: find 50 SaaS companies hiring SDRs in Germany, with the "
          "head of sales and a verified email for each.\n\n"
          "If you didn't ask for this, ignore this email; we won't send another.\n\n"
          "RouterGrowth · the OpenRouter for GTM\n"
          "https://www.routergrowth.com")


def send_opt_out_link(email: str, identifiers: list[str], url: str, hours: int) -> None:
    listed = "\n".join(f"- {i}" for i in identifiers)
    _send(email, "Confirm your RouterGrowth opt-out",
          "You asked RouterGrowth to stop looking you up and to stop delivering messages to you through our "
          f"service, for:\n{listed}\n\n"
          f"Open this link to confirm:\n{url}\n\n"
          f"The link works for {hours} hours. Once you confirm, we delete what our customers' workspaces hold "
          "about you and block future lookups and messages in every workspace.\n"
          "If you didn't request this, ignore this email; nothing changes without the link.\n\n"
          "RouterGrowth · https://www.routergrowth.com/privacy")


def send_lead_finder_results(email: str, site_domain: str, url: str, leads: list[dict]) -> None:
    lines = []
    for i, lead in enumerate(leads, 1):
        lines += [f"{i}. {lead.get('author') or lead.get('handle') or 'Unknown'} on {lead.get('platform_label')}"
                  f" ({lead.get('signal_label') or 'Lead'})",
                  f"   Why: {lead.get('why')}",
                  f"   Post: {lead.get('url') or lead.get('profile_url') or ''}",
                  f"   Opener: {lead.get('opener')}", ""]
    _send(email, f"{len(leads)} high-intent leads for {site_domain}",
          f"Here is what we found for {site_domain}: people asking for what you sell, and people visibly in the market for it.\n\n"
          + "\n".join(lines) +
          "The link in our first email still opens the same list, with the prompt that reruns the search for "
          f"50 more and adds verified emails. The tool: {url}\n\n"
          "Reply to this email if a lead is off; a person reads it.\n\n"
          "RouterGrowth · the OpenRouter for GTM\n"
          "https://www.routergrowth.com")
