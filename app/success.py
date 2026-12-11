"""The customer success desk is hosted only. Operator notices go to ADMIN_EMAILS."""


from .config import get_settings


def _operator_emails() -> set[str]:
    return {e.strip().lower() for e in get_settings().admin_emails.split(",") if e.strip()}
