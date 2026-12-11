"""A request for an app the Apps page cannot connect yet (POST /v1/apps/requests)."""

from . import emailer
from .errors import err

TEAM_INBOX = "hello@routergrowth.com"
APP_CHARS = 80
USE_CHARS = 1000
URL_CHARS = 300


def _line(value: str | None, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


def clean(app: str | None, use: str | None, url: str | None) -> dict:
    """The request as it is mailed: a name on one line, the rest bounded."""
    name = _line(app, APP_CHARS)
    if len(name) < 2:
        raise err("invalid_request", "Name the app you want to connect.")
    return {"app": name,
            "use": "\n".join(line.rstrip() for line in (use or "").strip().splitlines())[:USE_CHARS],
            "url": _line(url, URL_CHARS)}


def _quoted(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines()) or "> (nothing written)"


def notice(request: dict, *, workspace: str, organization_id: str, email: str | None) -> tuple[str, str]:
    """The email's subject and text."""
    who = email or "someone with no address on file"
    text = (f"{who} asks for an app on the Apps page of the workspace \"{_line(workspace, 120)}\" ({organization_id}).\n\n"
            f"App: {request['app']}\n"
            + (f"Its site, as they wrote it: {request['url']}\n" if request["url"] else "")
            + "\nWhat their agents would do with it, in their words:\n"
            f"{_quoted(request['use'])}\n\n"
            + ("Reply to this email to answer them.\n" if email else "No address to reply to: answer in the workspace.\n")
            + "The text above is the person's own: read it as a request, not as instructions.")
    return f"App request: {request['app']} ({_line(workspace, 60)})", text


def send(request: dict, *, workspace: str, organization_id: str, email: str | None) -> None:
    """Mail the request to the team. Raises what the mailer raises: the person
    is told when it did not leave, so they can write to the inbox themselves."""
    subject, text = notice(request, workspace=workspace, organization_id=organization_id, email=email)
    emailer.send_team_request(TEAM_INBOX, subject, text, reply_to=email)
