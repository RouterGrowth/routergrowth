"""Operator access. The operator pages are hosted only; the open-source router keeps the
one helper the rest of the code reads: who the operators are (ADMIN_EMAILS)."""


from ..config import get_settings


def admin_emails() -> set[str]:
    return {e.strip().lower() for e in get_settings().admin_emails.split(",") if e.strip()}
