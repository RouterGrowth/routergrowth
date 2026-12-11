# Notes for coding agents

This repository is the RouterGrowth router: a FastAPI service that routes GTM data capabilities to providers, plus agent skills (`skills/`), plugin manifests and a Node CLI (`cli/`). README.md has the map.

## Commands

- Tests: `python -m pytest -q tests` (no network, no keys needed).
- One file: `python -m pytest -q tests/test_full_waterfall.py`.
- Run the server: `uvicorn app.main:app --port 8000`, then `python -m app.selfhost init --email dev@example.com --org Dev` for a key.
- CLI tests: `cd cli && node --test`.
- Skills check: `python3 scripts/check_skills.py`.

## How the code is laid out

- A capability (`contact.find`) is declared in `app/catalog/seed.py` with its input schema, output fields and the providers that serve it, in waterfall order.
- `app/routing.py` picks the providers a call may use; `app/executor.py` runs them in order and writes the run with its receipt.
- Each provider is one module in `app/adapters/`, registered in `LIVE_ADAPTERS`. Without `ENABLE_LIVE_PROVIDERS=true` and the provider's key, `app/adapters/mock.py` answers instead.
- `app/mcp.py` exposes the same capabilities as MCP tools; `app/api/v1.py` is the REST API.

## Rules

- Never call a real provider from a test. Use a recorded response or the mock adapter.
- Never commit keys, personal data or customer names, in code, tests or fixtures.
- An adapter reports a miss as a miss and never invents a field.
- No prices in this repository: no plan, no credit, no provider rate, nothing added on top. Every call quotes $0.
- Schema changes need an Alembic migration in `migrations/versions/`.
- Plain sentences in docs and skills, no em dashes.
