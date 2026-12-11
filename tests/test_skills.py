import json
from urllib.parse import parse_qs, urlparse

SKILL = """---
name: cold-email-voice
description: Write a first cold email in our house voice. Use for any first email to a new lead.
---

# Cold email voice

Four lines, no greeting fluff. See references/examples.md for three good ones.
"""


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _sign_up(client, email, org="Acme"):
    code = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    r = client.post("/v1/auth/verify-code", json={"email": email, "code": code, "organization_name": org})
    assert r.status_code == 200, r.text
    return r.json()


def _team(client):
    owner = _sign_up(client, "owner@acme.com")
    r = client.post("/v1/team/invites", json={"email": "sam@acme.com", "role": "member"},
                    headers=_h(owner["session_token"]))
    link = parse_qs(urlparse(r.json()["dev_link"]).fragment)["invite"][0]
    member = client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"}).json()

    def key(who):
        return client.post("/v1/api-keys", json={"name": "agent", "environment": "test"},
                           headers=_h(who["session_token"])).json()["api_key"]
    return _h(key(owner)), _h(key(member))


def _mcp(client, headers, name, arguments=None):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments or {}}}, headers=headers)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return json.loads(result["content"][0]["text"]), result.get("isError", False)


def _names(client, headers):
    return [s["name"] for s in client.get("/v1/skills", headers=headers).json()["skills"]]


def test_personal_until_shared_then_every_teammate_agent_reads_it(client):
    owner, member = _team(client)
    r = client.post("/v1/skills", json={"content": SKILL, "files": {"references/examples.md": "Example one."}},
                    headers=owner)
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["created"] is True and saved["skill"]["scope"] == "personal" and saved["skill"]["version"] == 1
    assert saved["skill"]["description"].startswith("Write a first cold email")

    assert _names(client, member) == []
    assert client.get("/v1/skills/cold-email-voice", headers=member).status_code == 404
    listed, _ = _mcp(client, member, "skills")
    assert listed["skills"] == []

    r = client.patch("/v1/skills/cold-email-voice", json={"scope": "team"}, headers=owner)
    assert r.status_code == 200 and r.json()["skill"]["scope"] == "team"
    listed, _ = _mcp(client, member, "skills")
    entry = listed["skills"][0]
    assert entry["name"] == "cold-email-voice" and entry["author"] == "owner@acme.com"
    assert entry["yours"] is False and entry["can_change"] is False and entry["file_count"] == 1
    full, _ = _mcp(client, member, "skills", {"name": "cold-email-voice"})
    assert full["content"] == SKILL and full["files"] == [{"path": "references/examples.md", "size": 12}]
    assert "file=<path>" in full["how"]
    one, _ = _mcp(client, member, "skills", {"name": "cold-email-voice", "file": "references/examples.md"})
    assert one["content"] == "Example one."
    every, _ = _mcp(client, member, "skills", {"name": "cold-email-voice", "with_files": True})
    assert every["files"] == [{"path": "references/examples.md", "content": "Example one."}]

    init = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "2025-06-18"}}, headers=member)
    instructions = init.json()["result"]["instructions"]
    assert "- cold-email-voice: Write a first cold email in our house voice." in instructions


def test_only_the_author_or_an_admin_changes_a_team_skill(client):
    owner, member = _team(client)
    client.post("/v1/skills", json={"content": SKILL, "scope": "team"}, headers=owner)

    edited = SKILL.replace("Four lines", "Ten lines")
    r = client.post("/v1/skills", json={"content": edited}, headers=member)
    assert r.status_code == 403 and "save it under another name" in r.json()["error"]["message"]
    assert client.patch("/v1/skills/cold-email-voice", json={"scope": "personal"}, headers=member).status_code == 403
    assert client.delete("/v1/skills/cold-email-voice", headers=member).status_code == 403

    mine = SKILL.replace("cold-email-voice", "linkedin-note")
    assert client.post("/v1/skills", json={"content": mine, "scope": "team"}, headers=member).status_code == 200
    assert _names(client, owner) == ["cold-email-voice", "linkedin-note"]
    seen = {s["name"]: s for s in client.get("/v1/skills", headers=owner).json()["skills"]}
    assert seen["linkedin-note"]["can_change"] is True and seen["linkedin-note"]["yours"] is False
    r = client.patch("/v1/skills/linkedin-note", json={"scope": "personal"}, headers=owner)
    assert r.status_code == 200 and "its author alone" in r.json()["message"]
    assert _names(client, owner) == ["cold-email-voice"]
    assert _names(client, member) == ["cold-email-voice", "linkedin-note"]

    r = client.post("/v1/skills", json={"content": edited}, headers=owner).json()
    assert r["created"] is False and r["skill"]["version"] == 2
    assert client.post("/v1/skills", json={"content": edited}, headers=owner).json()["skill"]["version"] == 2
    assert client.delete("/v1/skills/cold-email-voice", headers=owner).status_code == 200
    assert _names(client, member) == ["linkedin-note"]


def test_a_hidden_personal_skill_keeps_its_name(client):
    owner, member = _team(client)
    client.post("/v1/skills", json={"content": SKILL}, headers=member)
    r = client.post("/v1/skills", json={"content": SKILL}, headers=owner)
    assert r.status_code == 409 and "another name" in r.json()["error"]["message"]
    assert "Four lines" not in r.text


def test_a_plain_markdown_file_gets_its_name_and_description(client):
    owner, _ = _team(client)
    plain = "# Weekly SEO check\n\nEvery Monday, compare our rankings with last week's and list the drops.\n"
    r = client.post("/v1/skills", json={"content": plain, "name": "Weekly SEO Check"}, headers=owner)
    assert r.status_code == 200, r.text
    skill = r.json()["skill"]
    assert skill["name"] == "weekly-seo-check"
    assert skill["description"] == "Every Monday, compare our rankings with last week's and list the drops."
    content = client.get("/v1/skills/weekly-seo-check", headers=owner).json()["content"]
    assert content.startswith("---\nname: weekly-seo-check\ndescription: ")
    assert content.endswith(plain)

    half = "---\nname: rival-ads\nallowed-tools: Bash\n---\n\nList the ads our rivals run this week.\n"
    r = client.post("/v1/skills", json={"content": half}, headers=owner)
    content = client.get("/v1/skills/rival-ads", headers=owner).json()["content"]
    assert content.startswith("---\ndescription: List the ads our rivals run this week.\nname: rival-ads\n"
                              "allowed-tools: Bash\n---")


def test_uploads_an_agent_could_not_use_are_refused(client):
    owner, _ = _team(client)

    def save(**body):
        return client.post("/v1/skills", json={"content": SKILL, **body}, headers=owner)

    assert save(files={"../../etc/passwd": "x"}).status_code == 400
    assert save(files={"SKILL.md": "x"}).status_code == 400
    assert "not a text file" in save(files={"logo.png": "\x89PNG\x00\x00"}).json()["error"]["message"]
    assert save(files={"big.md": "x" * 600_000}).status_code == 413
    assert save(scope="everyone").status_code == 400
    r = client.post("/v1/skills", json={"content": "\n\n"}, headers=owner)
    assert r.status_code == 400
    r = client.post("/v1/skills", json={"content": "---\nname: x\n---\n# Title only\n"}, headers=owner)
    assert r.status_code == 400 and "description" in r.json()["error"]["message"]
    r = save(files={"./references/a.md": "a", "/scripts/run.py": "print(1)", ".env.example": "KEY="})
    assert r.status_code == 200
    paths = [f["path"] for f in client.get("/v1/skills/cold-email-voice", headers=owner).json()["files"]]
    assert paths == [".env.example", "references/a.md", "scripts/run.py"]


def test_skill_write_from_an_agent(client):
    owner, member = _team(client)
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=member).json()
    names = [t["name"] for t in tools["result"]["tools"]]
    assert "skills" in names and "skill_write" in names and names[-1] == "balance"

    saved, err = _mcp(client, member, "skill_write", {"action": "save", "content": SKILL, "scope": "team",
                                                       "files": {"references/examples.md": "One."}})
    assert not err and saved["skill"]["scope"] == "team" and "everyone in the workspace" in saved["message"]
    assert _names(client, owner) == ["cold-email-voice"]
    _, err = _mcp(client, member, "skill_write", {"action": "delete", "name": "cold-email-voice"})
    assert err
    shared, err = _mcp(client, member, "skill_write", {"action": "share", "name": "cold-email-voice",
                                                        "scope": "personal"})
    assert not err and _names(client, owner) == []
    gone, err = _mcp(client, member, "skill_write", {"action": "delete", "name": "cold-email-voice",
                                                      "confirm": True})
    assert not err and gone["deleted"] == "cold-email-voice"


def test_a_loop_agent_reads_its_author_skills(client):
    from app import access, mcp, skills
    from app.db import SessionLocal
    from app.loops import AGENT_TOOLS, LoopAuth
    from app.models import Organization, User

    owner, member = _team(client)
    client.post("/v1/skills", json={"content": SKILL}, headers=member)
    client.post("/v1/skills", json={"content": SKILL.replace("cold-email-voice", "team-one"), "scope": "team"},
                headers=owner)
    assert "skills" in AGENT_TOOLS and "skill_write" not in AGENT_TOOLS

    db = SessionLocal()
    try:
        org = db.query(Organization).filter_by(name="Acme").one()
        sam = db.query(User).filter_by(email="sam@acme.com").one()
        auth = LoopAuth(org, "test", "lrun_x")
        access.set_actor(db, sam.id)
        assert [s["name"] for s in skills.listing(db, auth)["skills"]] == ["cold-email-voice", "team-one"]
        text = mcp.loop_instructions(auth, db)
        assert "- cold-email-voice:" in text and "- team-one:" in text
        access.set_actor(db, None)
        assert [s["name"] for s in skills.listing(db, auth)["skills"]] == ["team-one"]
        db.query(skills.Skill).delete()
        db.commit()
        assert "Workspace skills" not in mcp.loop_instructions(auth, db)
    finally:
        db.close()
