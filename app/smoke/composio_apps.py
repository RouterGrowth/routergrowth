"""python -m app.smoke.composio_apps <app>  (needs COMPOSIO_API_KEY)"""
import importlib
import os
import sys

from ._runner import run

ADAPTERS = {"slack": "SlackAdapter", "teams": "TeamsAdapter", "jira": "JiraAdapter", "salesforce": "SalesforceAdapter",
            "linkedinads": "LinkedInAdsAdapter"}


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


def payloads(app: str, connected: bool) -> dict[str, dict]:
    out = {f"{app}.account": {"name": "smoke"}, f"{app}.accounts": {}}
    if not connected:
        return out
    env, on = os.environ.get, {"account_id": "smoke"}
    if app == "slack":
        out["slack.channels"] = {**on, "limit": 20}
        if env("SLACK_SMOKE_CHANNEL"):
            out["slack.message"] = {**on, "channel": env("SLACK_SMOKE_CHANNEL"), "text": "RouterGrowth smoke test: you can delete this message."}
    elif app == "teams":
        out["teams.channels"] = {**on, "limit": 5}
        if env("TEAMS_SMOKE_TEAM") and env("TEAMS_SMOKE_CHANNEL"):
            out["teams.message"] = {**on, "team": env("TEAMS_SMOKE_TEAM"), "channel": env("TEAMS_SMOKE_CHANNEL"),
                                    "text": "RouterGrowth smoke test: you can delete this message."}
    elif app == "jira":
        out["jira.projects"] = {**on, "limit": 10}
        out["jira.search"] = {**on, "jql": env("JIRA_SMOKE_JQL") or "updated >= -30d ORDER BY updated DESC", "limit": 5}
        if env("JIRA_SMOKE_PROJECT"):
            out["jira.issue"] = {**on, "project": env("JIRA_SMOKE_PROJECT"), "summary": "RouterGrowth smoke test",
                                 "description": "Opened by the RouterGrowth Jira smoke. You can delete it."}
    elif app == "salesforce":
        out["salesforce.query"] = {**on, "soql": "SELECT Id, Name, Email, Company, Status FROM Lead ORDER BY CreatedDate DESC LIMIT 5"}
        if env("SALESFORCE_SMOKE_UPSERT"):
            out["salesforce.upsert"] = {**on, "records": [{"email": "smoke-test@routergrowth.com", "first_name": "Smoke",
                                                           "last_name": "Test", "company": "RouterGrowth", "lead_source": "RouterGrowth"}]}
    elif app == "linkedinads":
        out["linkedinads.ad_accounts"] = {**on, "include_test": True}
        if env("LINKEDINADS_SMOKE_ACCOUNT"):
            out["linkedinads.report"] = {**on, "ad_account_id": env("LINKEDINADS_SMOKE_ACCOUNT"), "days": 30}
            out["linkedinads.report:by-day"] = {**on, "ad_account_id": env("LINKEDINADS_SMOKE_ACCOUNT"), "days": 7, "segment": "date"}
            if env("LINKEDINADS_SMOKE_CAMPAIGN"):
                out["linkedinads.campaign"] = {**on, "ad_account_id": env("LINKEDINADS_SMOKE_ACCOUNT"),
                                               "campaign_id": env("LINKEDINADS_SMOKE_CAMPAIGN"), "status": "paused", "dry_run": True}
    return out


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ADAPTERS:
        print(f"usage: python -m app.smoke.composio_apps <{'|'.join(ADAPTERS)}> [capability ...]")
        return 2
    app = argv[0]
    mod = importlib.import_module(f"app.adapters.{app}")
    scoped = type("_Scoped", (getattr(mod, ADAPTERS[app]),), {"context": {"organization_id": "org_smoke0001", "resources": _Store()}})
    account = os.environ.get("COMPOSIO_SMOKE_ACCOUNT", "").strip()
    if account:
        scoped.context["resources"].put(mod.KIND, "smoke", account, {"status": "PENDING"})
    from ..config import get_settings
    return run(app, scoped, payloads(app, bool(account)), bool(get_settings().composio_api_key), mod.VERIFIED, argv[1:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
