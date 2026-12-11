"""What the Google adapters over a Composio connection share (2026-11-30):
reading Google's error body, the outcome of a refused call, who a connection
signed in as, and a date range. Not an adapter and not in LIVE_ADAPTERS."""

from datetime import date, datetime, timedelta, timezone

from ..errors import err
from .base import Outcome

USERINFO = "https://www.googleapis.com/oauth2/v3/userinfo"


def data(body: dict) -> dict:
    """Google's own JSON, out of the proxy's envelope."""
    inner = body.get("data")
    return inner if isinstance(inner, dict) else {}


def detail(body: dict) -> str:
    """Google's error as one line: {"error": {"code", "message", "status"}}."""
    inner = data(body)
    error = inner.get("error")
    if isinstance(error, dict):
        message, status = str(error.get("message") or "").strip(), str(error.get("status") or "").strip()
        return (f"{message} ({status})" if message and status else message or status)[:500]
    if isinstance(error, str):
        return str(inner.get("error_description") or error).strip()[:500]
    return str(inner.get("message") or inner.get("raw") or "").strip()[:500]


def refused(app: str, ns: str, name: str, code: int, body: dict, what: str) -> Outcome:
    """The outcome of a data call Google answered with an error. `what` names
    the thing that was read ("the site", "the property"), for the 403 and 404."""
    said = detail(body)
    if code == 429:
        return Outcome("provider_rate_limited", billable=False,
                       detail=f"{app} quota: {said or 'too many requests'}. Wait and send it again.")
    if code == 401:
        return Outcome("provider_error", billable=False,
                       detail=f"Google refused the connection \"{name}\": the access was removed in the Google account or "
                              f"lapsed. Run {ns}.account with name \"{name}\" to reconnect.")
    if code == 403:
        return Outcome("provider_error", billable=False,
                       detail=f"Google refused the read: {said or 'missing permission'}. The Google account behind "
                              f"\"{name}\" needs access to {what}.")
    if code == 404:
        return Outcome("provider_error", billable=False,
                       detail=f"Google does not know {what} for the connection \"{name}\": {said or 'not found'}.")
    if code == 400:
        return Outcome("provider_error", billable=False, detail=f"Google refused the request: {said or 'invalid argument'}.")
    return Outcome("provider_error", billable=False, detail=f"{app} HTTP {code}: {said or 'no detail'}")


def signed_in_as(body: dict) -> str:
    """The Google account a connection belongs to, from the userinfo answer:
    its address when the consent shared it, else its name."""
    inner = data(body)
    return str(inner.get("email") or inner.get("name") or "").strip()[:200]


def _day(value, field: str) -> date:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise err("invalid_request", f"{field} must be a day written YYYY-MM-DD, e.g. 2026-11-01.") from None


def date_range(payload: dict, *, default_days: int, max_days: int, lag_days: int) -> tuple[str, str]:
    """The days a report covers. Explicit start_date and end_date win; else
    the last `days` ending `lag_days` ago, the newest day Google has settled."""
    today = datetime.now(timezone.utc).date()
    days = payload.get("days")
    if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= max_days):
        raise err("invalid_request", f"days must be a whole number from 1 to {max_days}.")
    end = _day(payload["end_date"], "end_date") if payload.get("end_date") else today - timedelta(days=lag_days)
    if payload.get("start_date"):
        start = _day(payload["start_date"], "start_date")
        if days is not None:
            raise err("invalid_request", "Pass start_date or days, not both: days counts back from end_date.")
    else:
        start = end - timedelta(days=(days or default_days) - 1)
    if end > today:
        raise err("invalid_request", f"end_date is in the future; the newest day is {today.isoformat()}.")
    if start > end:
        raise err("invalid_request", "start_date must be on or before end_date.")
    if (end - start).days + 1 > max_days:
        raise err("invalid_request", f"The range covers {(end - start).days + 1} days; the most is {max_days}.")
    return start.isoformat(), end.isoformat()
