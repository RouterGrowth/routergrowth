import re

import pytest

from test_team import _h, _invite, _sign_up, _team_with_member, _uid


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _account(org_id, kind="linkedin_account", name="founder", provider="unipile", external_id="acc_1"):
    from app.models import OrganizationResource
    db = _db()
    row = OrganizationResource(organization_id=org_id, provider=provider, kind=kind, name=name,
                               external_id=external_id, meta={"status": "OK", "username": name})
    db.add(row)
    db.commit()
    rid = row.id
    db.close()
    return rid


def _store(org_id, user_id, provider="unipile"):
    from app import access
    from app.executor import ResourceStore
    db = _db()
    access.set_actor(db, user_id)
    return ResourceStore(db, org_id, provider)


def _allocate(client, owner, kind, ref_id, user_ids):
    r = client.put(f"/v1/team/access/{kind}/{ref_id}", json={"user_ids": user_ids}, headers=_h(owner["session_token"]))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_member_uses_an_account_only_once_it_is_allocated(client):
    from app.errors import ApiError
    owner, member = _team_with_member(client)
    org, mid, oid = owner["organization"]["id"], _uid(client, member), _uid(client, owner)
    rid = _account(org)

    assert [r["name"] for r in _store(org, oid).list("linkedin_account")] == ["founder"]
    assert _store(org, mid).list("linkedin_account") == []
    assert _store(org, mid).withheld("linkedin_account") == 1
    with pytest.raises(ApiError) as e:
        _store(org, mid).get("linkedin_account", "founder")
    assert e.value.code == "forbidden" and "not allocated to you" in e.value.message
    with pytest.raises(ApiError):
        _store(org, mid).find_by_external_id("linkedin_account", "acc_1")
    listed = client.get("/v1/linkedin/accounts", headers=_h(member["session_token"])).json()
    assert listed["accounts"] == [] and "allocated to you" in listed["next_step"]

    out = _allocate(client, owner, "account", rid, [mid])
    assert out["allocated_to"] == [mid]
    assert _store(org, mid).get("linkedin_account", "founder")["external_id"] == "acc_1"
    assert [a["name"] for a in client.get("/v1/linkedin/accounts", headers=_h(member["session_token"])).json()["accounts"]] == ["founder"]

    _allocate(client, owner, "account", rid, [])
    assert _store(org, mid).list("linkedin_account") == []


def test_what_a_member_connects_is_theirs(client):
    from app.errors import ApiError
    owner, member = _team_with_member(client)
    org, mid = owner["organization"]["id"], _uid(client, member)
    _, link = _invite(client, owner["session_token"], "kim@acme.com")
    kim = client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"}).json()

    _store(org, mid, "agentmail").put("inbox", "sam@acme-mail.com", "inb_1", {"domain": "acme-mail.com"})
    assert [i["name"] for i in _store(org, mid, "agentmail").list("inbox")] == ["sam@acme-mail.com"]
    assert _store(org, _uid(client, kim), "agentmail").list("inbox") == []
    with pytest.raises(ApiError):
        _store(org, _uid(client, kim), "agentmail").get("inbox", "sam@acme-mail.com")
    assert len(_store(org, _uid(client, kim), "agentmail").everything("inbox")) == 1
    view = client.get("/v1/team/access", headers=_h(owner["session_token"])).json()
    assert [(a["type"], a["name"], a["allocated_to"]) for a in view["accounts"]] == [("mailbox", "sam@acme-mail.com", [mid])]
    assert _store(org, mid, "agentmail").delete("inbox", "sam@acme-mail.com") is True
    assert client.get("/v1/team/access", headers=_h(owner["session_token"])).json()["accounts"] == []


def test_lists_are_shared_until_an_admin_restricts_one(client):
    owner, member = _team_with_member(client)
    _, link = _invite(client, owner["session_token"], "kim@acme.com")
    kim = client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"}).json()
    ho, hm, hk = _h(owner["session_token"]), _h(member["session_token"]), _h(kim["session_token"])
    rows = {"rows": [{"email": "a@b.co", "name": "A"}]}
    assert client.post("/v1/tables/leads/rows", json=rows, headers=ho).status_code == 200
    assert client.post("/v1/tables/partners/rows", json=rows, headers=ho).status_code == 200
    assert {t["table"] for t in client.get("/v1/tables", headers=hm).json()["items"]} == {"leads", "partners"}
    assert client.post("/v1/tables/leads/rows", json=rows, headers=hm).status_code == 200

    view = client.get("/v1/team/access", headers=ho).json()
    leads = next(t for t in view["lists"] if t["name"] == "leads")
    out = _allocate(client, owner, "list", leads["id"], [_uid(client, kim)])
    assert "restricted" in out["note"]
    assert {t["table"] for t in client.get("/v1/tables", headers=hm).json()["items"]} == {"partners"}
    r = client.get("/v1/tables/leads/rows", headers=hm)
    assert r.status_code == 403 and "restricted" in r.json()["error"]["message"]
    assert client.post("/v1/tables/leads/rows", json=rows, headers=hm).status_code == 403
    assert client.get("/v1/tables/leads/rows", headers=hk).status_code == 200
    assert client.get("/v1/tables/leads/rows", headers=ho).status_code == 200
    key = client.post("/v1/api-keys", json={"name": "sam", "environment": "test"}, headers=hm).json()["api_key"]
    assert client.get("/v1/tables/leads/rows", headers=_h(key)).status_code == 403
    assert "open to the whole team" in _allocate(client, owner, "list", leads["id"], [])["note"]
    assert client.get("/v1/tables/leads/rows", headers=hm).status_code == 200


def test_only_admins_allocate_and_only_to_people_here(client):
    owner, member = _team_with_member(client)
    rid = _account(owner["organization"]["id"])
    assert client.get("/v1/team/access", headers=_h(member["session_token"])).status_code == 403
    r = client.put(f"/v1/team/access/account/{rid}", json={"user_ids": [_uid(client, member)]},
                   headers=_h(member["session_token"]))
    assert r.status_code == 403
    stranger = _sign_up(client, "x@x.io", org="X")
    r = client.put(f"/v1/team/access/account/{rid}", json={"user_ids": [_uid(client, stranger)]},
                   headers=_h(owner["session_token"]))
    assert r.status_code == 400 and "Not in this workspace" in r.json()["error"]["message"]
    r = client.put(f"/v1/team/access/account/{rid}", json={"user_ids": []}, headers=_h(stranger["session_token"]))
    assert r.status_code == 404
    assert client.put("/v1/team/access/nope/x", json={"user_ids": []}, headers=_h(owner["session_token"])).status_code == 400


def test_removing_someone_clears_what_they_held(client):
    owner, member = _team_with_member(client)
    rid = _account(owner["organization"]["id"])
    mid = _uid(client, member)
    _allocate(client, owner, "account", rid, [mid])
    assert client.delete(f"/v1/team/members/{mid}", headers=_h(owner["session_token"])).status_code == 200
    assert client.get("/v1/team/access", headers=_h(owner["session_token"])).json()["accounts"][0]["allocated_to"] == []


def test_runs_carry_who_asked_and_account_runs_stay_with_them(client):
    from app.models import ApiRun
    owner, member = _team_with_member(client)
    org, mid, oid = owner["organization"]["id"], _uid(client, member), _uid(client, owner)
    ho, hm = _h(owner["session_token"]), _h(member["session_token"])
    r = client.post("/v1/run", json={"capability": "seo.serp", "input": {"keyword": "crm"}}, headers=hm)
    assert r.status_code == 200, r.text
    db = _db()
    assert db.get(ApiRun, r.json()["run_id"]).acting_user_id == mid
    for who, cap, provider in ((oid, "gmail.messages", "unipile"), (oid, "email.messages", "agentmail"),
                               (mid, "linkedin.messages", "unipile"), (None, "linkedin.messages", "unipile")):
        db.add(ApiRun(organization_id=org, capability=cap, provider=provider, status="succeeded",
                      acting_user_id=who, input={}, result={"messages": ["secret"]}))
    db.commit()
    ids = {x.capability + ":" + str(x.acting_user_id): x.id for x in db.query(ApiRun).filter_by(organization_id=org)}
    db.close()
    seen = client.get("/v1/runs", headers=hm).json()["items"]
    assert sorted(x["capability"] for x in seen) == ["linkedin.messages", "seo.serp"]
    assert len(client.get("/v1/runs", headers=ho).json()["items"]) == 5
    assert client.get(f"/v1/runs/{ids['gmail.messages:' + oid]}", headers=hm).status_code == 400
    assert client.get(f"/v1/runs/{ids['linkedin.messages:None']}", headers=hm).status_code == 400
    assert client.get(f"/v1/runs/{ids['linkedin.messages:' + mid]}", headers=hm).status_code == 200
    assert client.get(f"/v1/runs/{ids['gmail.messages:' + oid]}", headers=ho).status_code == 200


def test_a_member_reads_the_replies_of_their_own_accounts(client):
    from app.models import WorkspaceEvent
    owner, member = _team_with_member(client)
    org, mid = owner["organization"]["id"], _uid(client, member)
    _account(org, name="founder", external_id="acc_founder")
    mine = _account(org, name="sam", external_id="acc_sam")
    _allocate(client, owner, "account", mine, [mid])
    db = _db()
    for i, (acc, text) in enumerate([("acc_founder", "for the founder"), ("acc_sam", "for sam"),
                                     ("acc_founder", "founder again"), ("acc_sam", "sam again")]):
        db.add(WorkspaceEvent(organization_id=org, type="linkedin.message_received", provider="unipile",
                              provider_event_id=f"e{i}", data={"account_id": acc, "text": text}))
    db.add(WorkspaceEvent(organization_id=org, type="email.dmarc_report", provider="routergrowth",
                          provider_event_id="d1", data={"domain": "acme.com"}))
    db.commit()
    db.close()
    hm, ho = _h(member["session_token"]), _h(owner["session_token"])
    assert len(client.get("/v1/events", headers=ho).json()["items"]) == 5
    page = client.get("/v1/events?limit=2", headers=hm).json()
    texts = [e["data"].get("text") for e in page["items"]]
    rest = client.get(f"/v1/events?after={page['next_after']}", headers=hm).json()
    texts += [e["data"].get("text") or e["data"].get("domain") for e in rest["items"]]
    assert sorted(texts) == ["acme.com", "for sam", "sam again"]
    r = client.post("/v1/webhooks", json={"url": "https://example.com/hook"}, headers=hm)
    assert r.status_code == 403


def test_a_loop_runs_as_its_author_and_members_manage_their_own(client):
    from app import access, loops
    from app.errors import ApiError
    from app.models import Loop
    owner, member = _team_with_member(client)
    org, mid, oid = owner["organization"]["id"], _uid(client, member), _uid(client, owner)
    db = _db()
    for name, who in (("owner loop", oid), ("sam loop", mid), ("old loop", None)):
        db.add(Loop(organization_id=org, name=name, prompt="p", max_cost_micro=1, status="paused",
                    schedule={"every": "day", "at": "09:00", "timezone": "UTC"},
                    created_by_user_id=who))
    db.commit()
    by_name = {x.name: x.id for x in db.query(Loop).filter_by(organization_id=org)}
    access.set_actor(db, mid)
    assert [x["name"] for x in loops.listing(db, org)["items"]] == ["sam loop"]
    assert loops._loop_or_404(db, org, by_name["sam loop"]).name == "sam loop"
    with pytest.raises(ApiError):
        loops._loop_or_404(db, org, by_name["owner loop"])
    access.set_actor(db, oid)
    assert len(loops.listing(db, org)["items"]) == 3
    db.close()




def test_an_admin_reads_one_persons_activity_and_a_member_only_their_own(client):
    from datetime import datetime, timedelta, timezone

    from app.db import SessionLocal
    from app.models import ApiRun
    from test_team import _h, _sign_up, _team_with_member, _uid

    owner, member = _team_with_member(client)
    oid, mid = _uid(client, owner), _uid(client, member)
    org = owner["organization"]["id"]
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for who, capability, days_ago in ((oid, "people.search", 0), (mid, "email.send", 0), (mid, "email.send", 2),
                                          (None, "seo.serp", 40)):
            db.add(ApiRun(organization_id=org, capability=capability, status="succeeded", charged_micro=4000,
                          acting_user_id=who, created_at=now - timedelta(days=days_ago)))
        db.commit()
    admin, plain = _h(owner["session_token"]), _h(member["session_token"])

    team = client.get("/v1/runs/activity?days=90", headers=admin).json()
    assert "person" not in team and sum(i["runs"] for i in team["items"]) == 4
    sam = client.get(f"/v1/runs/activity?days=90&user_id={mid}", headers=admin).json()
    assert [(i["capability"], i["runs"]) for i in sam["items"]] == [("email.send", 1), ("email.send", 1)]
    assert sam["person"] == {"user_id": mid, "since": (now - timedelta(days=2)).date().isoformat()}
    me = client.get(f"/v1/runs/activity?days=90&user_id={oid}", headers=admin).json()
    assert [(i["capability"], i["runs"]) for i in me["items"]] == [("people.search", 1)]

    own = client.get(f"/v1/runs/activity?days=90&user_id={mid}", headers=plain)
    assert own.status_code == 200 and sum(i["runs"] for i in own.json()["items"]) == 2
    refused = client.get(f"/v1/runs/activity?days=90&user_id={oid}", headers=plain)
    assert refused.status_code == 403 and "admins" in refused.json()["error"]["message"]
    listed = client.get(f"/v1/runs?user_id={mid}", headers=plain).json()["items"]
    assert [r["capability"] for r in listed] == ["email.send", "email.send"]
    assert len(client.get(f"/v1/runs?user_id={oid}", headers=admin).json()["items"]) == 1
    assert client.get(f"/v1/runs?user_id={oid}", headers=plain).status_code == 403
    stranger = _sign_up(client, "x@x.io", org="X")
    assert client.get(f"/v1/runs/activity?user_id={_uid(client, stranger)}", headers=admin).status_code == 404
