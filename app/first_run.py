"""The first job a new workspace is offered, by the use case its owner picked
at signup (onboarding.USE_CASES)."""
from datetime import datetime, timezone
from urllib.parse import quote

from sqlalchemy.orm import Session

from . import abuse, verification
from .config import get_settings
from .models import ApiRun, Organization, OrganizationMembership, User
from .onboarding import primary_use_case, use_cases

JOBS = {
    "leads": ("Find your first 5 prospects",
              "Use RouterGrowth to find 5 companies that could buy from {site} and the right person at each "
              "(name, title, LinkedIn). This is my first run: use my free credit, keep it under $0.25, and show "
              "me the list with one line on why each one fits."),
    "outbound": ("Find 5 people to email",
                 "Use RouterGrowth to find 5 companies that fit the ideal buyer of {site} and the right person at "
                 "each, with a verified work email. This is my first run: use my free credit and keep it under "
                 "$0.30. Show me the list. Do not send anything."),
    "seo": ("Check your AI visibility",
            "Use RouterGrowth to check whether ChatGPT mentions {site} when a buyer asks about our category. Pick "
            "the most likely buyer question yourself. This is my first run: use my free credit, keep it under "
            "$0.10, and show me what the answer says and which sources it cites."),
    "social": ("Find 5 conversations to join",
               "Use RouterGrowth to find 5 posts from the last week on X or Reddit where people discuss the problem "
               "{site} solves. This is my first run: use my free credit and keep it under $0.10. Link each post "
               "and draft a short reply for my review. Do not post anything."),
    "ads": ("See your competitor's ads",
            "Use RouterGrowth to pull the ads that the main competitor of {site} is running right now. Work out the "
            "competitor yourself. This is my first run: use my free credit, keep it under $0.15, and summarize "
            "the angles they push."),
    "product": ("Make one live API call",
                "Use RouterGrowth to enrich {site} in one company lookup: size, industry, location and what it "
                "sells. This is my first run: use my free credit and keep it under $0.10. Then show me the "
                "request you sent, the response and what it cost."),
    "exploring": ("Look up your own company",
                  "Use RouterGrowth to look up {site} the way a salesperson would: size, tech stack, recent news "
                  "and open roles. This is my first run: use my free credit, keep it under $0.20, and tell me "
                  "what stands out."),
}
DEFAULT = "leads"

OPEN_URLS = {"claude": "https://claude.ai/new?q=", "chatgpt": "https://chatgpt.com/?q=", "app": None}


def open_base(app: str) -> str:
    return f"{get_settings().chat_url.rstrip('/')}/?query=" if app == "app" else OPEN_URLS[app]
AGENTS = (("routergrowth-chat", "RouterGrowth Chat", "app"),
          ("claude-code", "Claude Code", None), ("claude", "Claude", "claude"), ("cursor", "Cursor", None),
          ("codex", "Codex", None), ("chatgpt", "ChatGPT", "chatgpt"), ("openai", "ChatGPT", "chatgpt"),
          ("windsurf", "Windsurf", None), ("visual studio code", "VS Code", None), ("vscode", "VS Code", None),
          ("gemini", "Gemini CLI", None), ("cline", "Cline", None), ("goose", "Goose", None), ("zed", "Zed", None))


def agent(client_name: str | None) -> tuple[str, str | None] | None:
    """(how people call it, its chat link key or None) for a client name we
    know, else None: an unknown name (a proxy, a script) is not printed."""
    name = (client_name or "").lower()
    return next(((label, app) for key, label, app in AGENTS if key in name), None)


def work_domain(email: str | None) -> str | None:
    domain = abuse.email_domain(email) if email else ""
    return domain if domain and domain not in abuse.FREE_MAIL else None


def job(use_case: str | None, email: str | None = None) -> dict:
    """The first job for this answer: title, prompt and the chat links."""
    use_case = primary_use_case(use_case)
    key = use_case if use_case in JOBS else DEFAULT
    title, prompt = JOBS[key]
    domain = work_domain(email)
    prompt = prompt.format(site=f"my company ({domain})" if domain else "my company (ask me for its website first)")
    return {"use_case": key, "title": title, "prompt": prompt,
            "open": {app: open_base(app) + quote(prompt) for app in OPEN_URLS}}


def email_link(use_case: str | None, email: str | None, app: str = "claude") -> str:
    """The short /v1/first-job/open link for an email: it redirects to a new
    chat with the first job filled in."""
    domain = work_domain(email)
    use_case = primary_use_case(use_case)
    query = f"app={app}&use_case={use_case if use_case in JOBS else DEFAULT}" + (f"&site={domain}" if domain else "")
    return f"{get_settings().public_api_url.rstrip('/')}/v1/first-job/open?{query}"


OWN_APP = "routergrowth-chat"
LIST_CALLS = {"initialize", "server/discover", "tools/list"}


def connect_detail(agent_calls: dict | None) -> str | None:
    """How far a connected workspace that never ran got with its agent:
    "authorized" (the client connected and listed the tools, nobody asked it
    anything), "talked" (tools were called), "app" (the tools were called by
    our own app, app.routergrowth.com, whose pages read their lists through
    MCP: a person opened pages there, no agent of theirs is connected) or None
    (no record: connected before the count existed, or by API key outside MCP).
    The client is the last one that sent initialize, so a workspace that uses
    both the app and its own agent reads as whichever connected last."""
    tools = (agent_calls or {}).get("tools") or {}
    if not tools:
        return None
    if not set(tools) - LIST_CALLS:
        return "authorized"
    return "app" if OWN_APP in ((agent_calls or {}).get("client") or "").lower() else "talked"


def tools_called(agent_calls: dict | None) -> str:
    """'balance 2, discover 1': the tools called before the first run."""
    tools = {k: v for k, v in ((agent_calls or {}).get("tools") or {}).items() if k not in LIST_CALLS}
    return ", ".join(f"{k} {v}" for k, v in sorted(tools.items(), key=lambda kv: -kv[1]))


def owner(db: Session, organization_id: str) -> User | None:
    return (db.query(User).join(OrganizationMembership, OrganizationMembership.user_id == User.id)
            .filter(OrganizationMembership.organization_id == organization_id)
            .order_by(OrganizationMembership.created_at).first())


def has_run(db: Session, organization_id: str) -> bool:
    """A run that got past the gates. A run blocked before routing (empty
    wallet, unverified email, a cap) does not count."""
    return (db.query(ApiRun.id).filter(ApiRun.organization_id == organization_id, ApiRun.status != "blocked")
            .first()) is not None


def hint(db: Session, organization_id: str) -> dict | None:
    """The first_run block MCP tool results carry while a workspace has not run
    anything: the job that fits what its owner said they want, for the agent to
    offer. None once the workspace has run something."""
    if has_run(db, organization_id):
        return None
    person = owner(db, organization_id)
    j = job(person.use_case if person else None, person.email if person else None)
    from .onboarding import USE_CASES
    labels = dict(USE_CASES)
    wants = ", ".join(labels[k] for k in use_cases(person.use_case) if k in labels) if person else None
    if verification.locked(db, organization_id):
        dashboard = f"{get_settings().public_web_url.rstrip('/')}/dashboard"
        note = ("This workspace has not run anything yet and is waiting for its owner to verify their email: "
                f"until then every run is refused. Point them to {dashboard} (Send code), then offer this first job.")
    else:
        note = ("This workspace has not run anything yet. "
                + (f"Its owner said they want: {wants.lower()}. " if wants else "")
                + "This first job fits and runs on the signup credit. Offer it to the user and run it if they agree.")
    return {"note": note, "title": j["title"], "prompt": j["prompt"]}


def record_tool_call(db: Session, organization_id: str, tool: str, client: str | None = None) -> None:
    """Count one MCP call (a tool name, or initialize / tools/list) on a workspace that has not run anything yet,
    and keep the name the client gave on initialize (which agent it is). Stops
    counting after the first run, so it costs a write only during onboarding."""
    org = db.get(Organization, organization_id)
    if org is None or (org.agent_calls or {}).get("ran"):
        return
    now = datetime.now(timezone.utc).isoformat()
    calls = dict(org.agent_calls or {})
    if has_run(db, organization_id):
        calls["ran"] = True
    else:
        tools = dict(calls.get("tools") or {})
        tools[tool] = tools.get(tool, 0) + 1
        calls.update(tools=tools, last_at=now)
        calls.setdefault("first_at", now)
        if client:
            calls["client"] = client[:80]
    org.agent_calls = calls
    db.commit()
