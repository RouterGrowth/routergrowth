from test_team import _connect, _h, _invite, _sign_up, _team_with_member, _uid


def _make(client, who, name="leads"):
    r = client.post("/v1/tables", json={"name": name}, headers=_h(who["session_token"]))
    assert r.status_code == 201, r.text
    return r.json()


def _hand(client, who, name, user_id, token=None):
    return client.put(f"/v1/tables/{name}/owner", json={"user_id": user_id},
                      headers=_h(token or who["session_token"]))


def test_the_creator_owns_the_list_and_it_shows_by_name(client):
    owner, member = _team_with_member(client)
    made = _make(client, member)
    assert made["owner"] == {"user_id": _uid(client, member), "name": "sam"}
    listed = client.get("/v1/tables", headers=_h(owner["session_token"])).json()["items"]
    assert [(t["table"], t["owner"]["name"]) for t in listed] == [("leads", "sam")]
    assert client.get("/v1/tables/leads", headers=_h(owner["session_token"])).json()["owner"]["name"] == "sam"
    r = client.post("/v1/tables/companies/rows", json={"rows": [{"domain": "acme.com"}]},
                    headers=_h(owner["session_token"]))
    assert r.status_code == 200, r.text
    assert client.get("/v1/tables/companies", headers=_h(owner["session_token"])).json()["owner"]["name"] == "owner"
    team = client.get("/v1/team", headers=_h(member["session_token"])).json()
    assert {m["name"]: m["you"] for m in team["members"]} == {"owner": False, "sam": True}


def test_a_list_from_before_owners_has_none(client):
    from app.db import SessionLocal
    from app.models import DataTable
    owner = _sign_up(client, "owner@acme.com")
    _make(client, owner)
    db = SessionLocal()
    db.query(DataTable).update({"owner_user_id": None})
    db.commit()
    db.close()
    assert client.get("/v1/tables", headers=_h(owner["session_token"])).json()["items"][0]["owner"] is None


def test_an_admin_hands_a_list_to_a_teammate_and_clears_it(client):
    owner, member = _team_with_member(client)
    _make(client, owner)
    mid = _uid(client, member)
    out = _hand(client, owner, "leads", mid)
    assert out.status_code == 200, out.text
    assert out.json()["owner"] == {"user_id": mid, "name": "sam"} and out.json()["table"] == "leads"
    cleared = _hand(client, owner, "leads", None)
    assert cleared.status_code == 200 and cleared.json()["owner"] is None


def test_a_member_changes_only_the_lists_they_own(client):
    owner, member = _team_with_member(client)
    _make(client, owner, "theirs")
    _make(client, member, "mine")
    oid, mid = _uid(client, owner), _uid(client, member)
    refused = _hand(client, member, "theirs", mid)
    assert refused.status_code == 403 and "owner" in refused.json()["error"]["message"]
    assert client.get("/v1/tables/theirs", headers=_h(owner["session_token"])).json()["owner"]["user_id"] == oid
    assert _hand(client, member, "mine", oid).status_code == 200
    assert _hand(client, member, "mine", mid).status_code == 403


def test_the_new_owner_must_be_on_the_team_and_able_to_open_the_list(client):
    owner, member = _team_with_member(client)
    stranger = _sign_up(client, "x@x.io", org="X")
    _make(client, owner)
    r = _hand(client, owner, "leads", _uid(client, stranger))
    assert r.status_code == 400 and "member of this workspace" in r.json()["error"]["message"]
    assert _hand(client, owner, "leads", "usr_nobody").status_code == 400
    assert _hand(client, owner, "nope", _uid(client, member)).status_code == 404
    _, link = _invite(client, owner["session_token"], "kim@acme.com")
    kim = client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"}).json()
    access = client.get("/v1/team/access", headers=_h(owner["session_token"])).json()
    ref = next(item["id"] for item in access["lists"] if item["name"] == "leads")
    done = client.put(f"/v1/team/access/list/{ref}", json={"user_ids": [_uid(client, kim)]},
                      headers=_h(owner["session_token"]))
    assert done.status_code == 200, done.text
    r = _hand(client, owner, "leads", _uid(client, member))
    assert r.status_code == 400 and "restricted" in r.json()["error"]["message"]
    assert _hand(client, owner, "leads", _uid(client, kim)).status_code == 200
    assert _hand(client, member, "leads", _uid(client, member)).status_code == 403


def test_someone_who_left_still_shows_as_the_owner(client):
    owner, member = _team_with_member(client)
    _make(client, member)
    gone = client.delete(f"/v1/team/members/{_uid(client, member)}", headers=_h(owner["session_token"]))
    assert gone.status_code == 200, gone.text
    assert client.get("/v1/tables/leads", headers=_h(owner["session_token"])).json()["owner"]["name"] == "sam"


def test_routergrowths_own_app_reads_the_team_and_hands_a_list_on(client, monkeypatch):
    owner, member = _team_with_member(client)
    _make(client, owner)
    mid = _uid(client, member)
    app = _connect(client, owner["session_token"], first_party=True, monkeypatch=monkeypatch).json()["access_token"]
    team = client.get("/v1/team", headers=_h(app)).json()
    assert team["can_manage"] is True and [m["name"] for m in team["members"]] == ["owner", "sam"]
    assert _hand(client, owner, "leads", mid, token=app).json()["owner"]["name"] == "sam"
    access = client.get("/v1/team/access", headers=_h(app))
    assert access.status_code == 200 and {"members", "accounts"} <= set(access.json())


def test_another_connected_app_does_neither(client):
    owner, member = _team_with_member(client)
    _make(client, owner)
    other = _connect(client, owner["session_token"]).json()["access_token"]
    assert client.get("/v1/team", headers=_h(other)).status_code == 403
    assert client.get("/v1/team/access", headers=_h(other)).status_code == 403
    assert _hand(client, owner, "leads", _uid(client, member), token=other).status_code == 403
