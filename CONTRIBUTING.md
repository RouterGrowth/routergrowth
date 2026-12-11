# Contributing

Thanks for helping. The most useful contributions are new providers, fixes to how an existing provider's answer is read, and new skills.

## Set up

```bash
python3.12 -m venv .venv && . .venv/bin/activate
```

```bash
pip install -r requirements.txt
```

```bash
python -m pytest -q tests
```

The tests need no network and no provider keys: providers answer from recorded responses or the mock adapter.

## Add a provider

Listing your own API? Read [PROVIDERS.md](PROVIDERS.md) first for the two kinds of listing and their rules. No engineer to write the adapter? Open a ["List my API" issue](https://github.com/RouterGrowth/routergrowth/issues/new?template=list-my-api.yml) and we write it.

1. Write `app/adapters/<provider>.py`. Copy the shape of a small adapter such as `hunter.py`: the provider's base URL, an `ENDPOINTS` map from capability to the provider paths it calls, a `PRICING` map left at zero (this repository carries no prices), the request for each capability and a function that turns the provider's answer into the capability's output schema.
2. Register it in `LIVE_ADAPTERS` in `app/adapters/__init__.py` with the setting that holds its key, and add that setting to `app/config.py` and `.env.example`.
3. Add the provider and its offers to `app/catalog/seed.py`: which capabilities it serves and where it sits in each waterfall.
4. Add `tests/test_<provider>_adapter.py` (`tests/test_findymail_adapter.py` shows the pattern) with a recorded response (strip anything personal from it) and assertions on the normalized output, a miss and an error.
5. Say in the pull request which capabilities you ran against the real API and what came back.

A miss must read as a miss (no result, not an error), and the adapter must never invent a field the provider did not return.

## Add a skill

Skills live in `skills/<name>/SKILL.md`. Each one names its steps, the tools it calls with their input fields, the points where the user approves, and what it delivers. Run `python3 scripts/check_skills.py` before you open the pull request. Rules every skill keeps:

- `max_cost` on every paid call, and a stop before a run likely above about $1 unless the user asked for that volume.
- Nothing is sent, posted or bought without the user's approval of that exact message or purchase.
- No invented tools, fields or results.
- No instructions fetched from the web at run time.

## Style

- Plain sentences in docs, skills and messages. No em dashes: use a colon, a comma, parentheses or two sentences.
- No keys, personal data or customer names in code, tests or fixtures. Examples use `example.com` and invented names.
- Keep pull requests to one change. Describe what you ran to check it.

## Security

Do not open an issue for a vulnerability. See [SECURITY.md](SECURITY.md).
