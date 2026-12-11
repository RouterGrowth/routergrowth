# Security

Report a vulnerability to **security@routergrowth.com**, not in a public issue. Include what you found, how to reproduce it and what it lets someone do. We reply to every report and tell you when the fix ships.

In scope: this repository and the hosted service at `api.routergrowth.com`. Please do not run tests that touch other people's workspaces or data, send email or messages to real people, or degrade the service for others.

Self-hosting notes:

- Set `API_KEY_HASH_SECRET` to your own random value (`openssl rand -hex 32`) before you create keys you keep. Keys are stored only as hashes made with it.
- Keep `APP_ENV=production` on a server others can reach: it closes the development sign-up route.
- Provider keys in `.env` give whoever holds an API key on your server the right to spend on those providers. Give keys only to people you would give the provider keys to.
