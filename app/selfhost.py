"""Commands for running your own router.

    python -m app.selfhost init --email you@company.com --org "Acme"

creates the tables if they are missing, then a user, a workspace and a live API key on the
database DATABASE_URL names, and prints the key once. Run it again to add another workspace."""
import argparse
import os
import sys

from .billing import unlimited_orgs
from .config import get_settings
from .db import SessionLocal
from .models import ApiKey, Organization, OrganizationMembership, User
from .security import generate_api_key, hash_api_key, key_parts


def init(email: str, org_name: str) -> tuple[str, str]:
    """Create a user (or reuse the one with this email), a workspace it owns and a live key.
    Returns (workspace id, raw key); only the key's hash is stored."""
    from . import main  # noqa: F401  importing the app creates the tables and missing columns

    with SessionLocal() as db:
        user = db.query(User).filter_by(email=email).first()
        if user is None:
            user = User(email=email)
            db.add(user)
        org = Organization(name=org_name)
        db.add(org)
        db.flush()
        db.add(OrganizationMembership(organization_id=org.id, user_id=user.id, role="owner"))
        raw_key = generate_api_key("live")
        environment, prefix, suffix = key_parts(raw_key)
        db.add(ApiKey(organization_id=org.id, environment=environment, key_prefix=prefix,
                      key_hash=hash_api_key(raw_key), display_suffix=suffix, name="self-hosted key"))
        db.commit()
        return org.id, raw_key


def _notes() -> list[str]:
    settings = get_settings()
    notes = []
    if "*" not in unlimited_orgs():
        notes.append("UNLIMITED_ORG_IDS is not *: each workspace keeps a wallet, which starts empty, and "
                     "scheduled loops skip while it is empty. Set UNLIMITED_ORG_IDS=* to run every "
                     "workspace without a wallet.")
    if not settings.enable_live_providers:
        notes.append("ENABLE_LIVE_PROVIDERS is off: every capability answers from the mock adapter. "
                     "Set it to true and add provider keys to reach real data.")
    elif settings.mock_fallback:
        notes.append("Hacker News search answers with real data now. Every capability you have no "
                     "provider key for answers from the mock adapter, marked \"simulated\": true. Add "
                     "keys to .env to make them real, and set MOCK_FALLBACK=false to refuse instead.")
    if settings.api_key_hash_secret == "dev-only-api-key-hash-secret":
        notes.append("API_KEY_HASH_SECRET is the development default. Set your own "
                     "(openssl rand -hex 32) before you mint keys you keep: changing it later "
                     "invalidates every key.")
    return notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.selfhost")
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("init", help="create a user, a workspace and a live API key")
    first.add_argument("--email", required=True)
    first.add_argument("--org", required=True, help="the workspace name")
    args = parser.parse_args(argv)

    org_id, raw_key = init(args.email.strip().lower(), args.org.strip())
    url = os.environ.get("PUBLIC_API_URL") or get_settings().public_api_url
    print(f"workspace  {org_id}")
    print(f"api key    {raw_key}")
    print("Store the key now: it is shown only once.")
    print(f"\nTry it:\n  curl -s {url}/v1/discover -H 'Authorization: Bearer {raw_key}' "
          "-H 'Content-Type: application/json' -d '{\"query\": \"find a work email\"}'")
    for note in _notes():
        print(f"\nNote: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
