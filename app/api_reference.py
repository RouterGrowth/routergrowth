"""The OpenAPI document behind /api-reference, completed for readers."""
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

SERVER = "https://api.routergrowth.com"
DOCS = "https://www.routergrowth.com/docs/"

PAGES: tuple[tuple[str, str], ...] = (
    ("/v1/catalog/providers", "api/endpoints"),
    ("/v1/catalog", "api/discover"),
    ("/v1/discover", "api/discover"),
    ("/v1/inspect", "api/inspect"),
    ("/v1/run", "api/run"),
    ("/v1/runs", "api/runs"),
    ("/v1/history", "api/runs#history-for-a-subject"),
    ("/v1/watch", "api/watch"),
    ("/v1/loops", "api/loops"),
    ("/v1/events", "api/webhooks"),
    ("/v1/webhooks", "api/webhooks"),
    ("/v1/tables", "api/tables"),
    ("/v1/suppressions", "api/tables#suppressions"),
    ("/v1/outbound-guard", "api/tables"),
    ("/v1/features", "api/tables"),
    ("/v1/spend-guard", "api/overview#spend-guard"),
    ("/v1/wallet/topups/x402", "api/wallet#top-up-with-usdc-x402"),
    ("/v1/wallet", "api/wallet"),
    ("/v1/plan", "api/wallet#monthly-plan"),
    ("/v1/referrals", "api/wallet#referrals"),
    ("/v1/api-keys", "api/keys"),
    ("/v1/skills", "team-skills"),
    ("/v1/team", "team"),
    ("/v1/workspaces", "team#switch-workspace"),
    ("/v1/email", "email-sending"),
    ("/v1/linkedin", "connected-accounts"),
    ("/v1/instagram", "connected-accounts"),
    ("/v1/whatsapp", "connected-accounts"),
    ("/v1/gmail", "connected-accounts"),
    ("/v1/outlook", "connected-accounts"),
    ("/v1/connected-apps", "quickstart-mcp#disconnect-an-app"),
    ("/v1/auth", "api/overview"),
    ("/feedback", "api/feedback"),
    ("/.well-known/agent-feedback", "api/feedback"),
)

TAGS: tuple[tuple[str, str, str], ...] = (
    ("catalog", "Discover, inspect and the public catalog: capabilities, providers and raw endpoints, "
                "with their prices.", "api/discover"),
    ("runs", "Run a capability or a raw endpoint; list, fetch and cancel runs; read what was already "
             "done to a subject.", "api/run"),
    ("watches", "Saved queries: each refresh returns only the new and changed records.", "api/watch"),
    ("loops", "Jobs set once that an agent runs on a schedule, under a per-run cap. Early access, per workspace.", "api/loops"),
    ("events", "Replies, bounces and account events, read as one stream or pushed as signed webhooks.",
     "api/webhooks"),
    ("tables", "Workspace tables, the suppression list and the repeat-send guard.", "api/tables"),
    ("wallet", "Balance, ledger, top-ups, invoices, the monthly plan and the spend guard.", "api/wallet"),
    ("referrals", "Your referral link and its terms.", "api/wallet#referrals"),
    ("keys", "List and revoke API keys. Minting a key needs a dashboard session.", "api/keys"),
    ("skills", "Skills people in the workspace saved for their agents: SKILL.md and its files, kept for one "
               "person or shared with the team.", "team-skills"),
    ("team", "People in the workspace, their roles and invites, and switching workspace. Dashboard session for changes.", "team"),
    ("email", "The sending domains and inboxes the workspace owns.", "email-sending"),
    ("linkedin", "Connected LinkedIn accounts.", "connected-accounts"),
    ("instagram", "Connected Instagram accounts.", "connected-accounts"),
    ("whatsapp", "Connected WhatsApp accounts.", "connected-accounts"),
    ("gmail", "Connected Gmail accounts.", "connected-accounts"),
    ("outlook", "Connected Outlook and Microsoft 365 mailboxes.", "connected-accounts"),
    ("feedback", "Report a bug, a missing capability or a misleading doc on the Agent Feedback Protocol. "
                 "No key needed.", "api/feedback"),
    ("auth", "Dashboard sign-in. Integrations authenticate with a bearer API key and never need these.",
     "api/overview"),
)

ERROR = {
    "type": "object",
    "required": ["error"],
    "properties": {"error": {
        "type": "object",
        "required": ["code", "message", "request_id"],
        "properties": {
            "code": {"type": "string", "description": "Stable, machine-readable error code.",
                     "examples": ["insufficient_balance"]},
            "message": {"type": "string", "description": "What happened and what to do next, for a person."},
            "request_id": {"type": "string", "description": "Also sent as the X-Request-Id header.",
                           "examples": ["req_1f2e3d4c5b6a49788796a5b4c3d2e1f0"]},
            "details": {"type": "object", "additionalProperties": True,
                        "description": "Extra context for some codes, such as add_funds links or the "
                                       "fields that failed validation."},
        },
    }},
}


def page_for(path: str) -> str | None:
    for prefix, page in PAGES:
        if path == prefix or path.startswith(prefix + "/"):
            return page
    return None


def build(app: FastAPI) -> dict:
    schema = get_openapi(title=app.title, version=app.version, description=app.description,
                         routes=app.routes)
    schema["servers"] = [{"url": SERVER}]
    schema["tags"] = [{"name": name, "description": summary,
                       "externalDocs": {"url": DOCS + page}} for name, summary, page in TAGS]
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    components["Error"] = ERROR
    for name in ("HTTPValidationError", "ValidationError"):
        components.pop(name, None)
    envelope = {"description": "Any error. Codes, statuses and retry guidance: " + DOCS + "api/errors",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    for path, operations in schema.get("paths", {}).items():
        page = page_for(path)
        for operation in operations.values():
            responses = operation.setdefault("responses", {})
            responses.pop("422", None)
            responses["default"] = envelope
            if page:
                operation["externalDocs"] = {"url": DOCS + page}
    return schema


def install(app: FastAPI) -> None:
    def openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = build(app)
        return app.openapi_schema
    app.openapi = openapi
