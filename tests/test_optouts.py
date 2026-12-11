from app import optouts
from app.models import ApiRun, DataRow, OptOut, ProviderAttempt


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _opt_out(client, email, *others):
    r = client.post("/v1/privacy/opt-out", json={"email": email, "identifiers": list(others), "elapsed_ms": 5000})
    assert r.status_code == 200, r.text
    token = r.json()["dev_link"].split("?t=", 1)[1]
    seen = client.post("/v1/privacy/opt-out/preview", json={"token": token}).json()
    assert seen["status"] == "pending"
    done = client.post("/v1/privacy/opt-out/confirm", json={"token": token})
    assert done.status_code == 200, done.text
    return token, done.json()


def _run(c, h, capability, payload, max_cost="1"):
    return c.post("/v1/run", headers=h, json={"capability": capability, "input": payload,
                                              "routing": {"max_cost": max_cost}})


def _second_workspace(client):
    r = client.post("/v1/dev/signup", json={"email": "other@example.com", "organization_name": "Other"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['api_key']}"}


def test_the_public_request_needs_the_emailed_link(client):
    r = client.post("/v1/privacy/opt-out", json={"email": "jane@acme.com", "elapsed_ms": 5000,
                                                 "identifiers": ["https://www.linkedin.com/in/jane-doe/", "+351 912 345 678",
                                                                 "https://instagram.com/janedoe"]})
    assert r.status_code == 200 and r.json()["status"] == "sent"
    db = _db()
    assert db.query(OptOut).count() == 0
    db.close()
    token = r.json()["dev_link"].split("?t=", 1)[1]
    first = client.post("/v1/privacy/opt-out/confirm", json={"token": token}).json()
    assert first["status"] == "done"
    assert first["identifiers"] == ["jane@acme.com", "linkedin.com/in/jane-doe", "+351912345678", "instagram:janedoe"]
    again = client.post("/v1/privacy/opt-out/confirm", json={"token": token}).json()
    assert again["status"] == "done" and again["confirmed_at"] == first["confirmed_at"]
    db = _db()
    assert {(o.kind, o.value) for o in db.query(OptOut)} == {
        ("email", "jane@acme.com"), ("linkedin", "in/jane-doe"), ("phone", "351912345678"), ("handle", "instagram:janedoe")}
    db.close()

    bad = client.post("/v1/privacy/opt-out", json={"email": "jane@acme.com", "identifiers": ["call me maybe"],
                                                   "elapsed_ms": 5000})
    assert bad.status_code == 400 and bad.json()["error"]["details"]["invalid"] == ["call me maybe"]
    assert client.post("/v1/privacy/opt-out", json={"email": "nope"}).status_code == 400
    bot = client.post("/v1/privacy/opt-out", json={"email": "x@acme.com", "company_url": "spam", "elapsed_ms": 5000})
    assert bot.status_code == 200 and "dev_link" not in bot.json()
    assert client.post("/v1/privacy/opt-out/confirm", json={"token": "x" * 43}).status_code == 404


def test_a_send_to_someone_who_opted_out_is_blocked_in_every_workspace(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    _opt_out(c, "jane@acme.com", "https://www.linkedin.com/in/jane-doe")
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    for headers in (h, _second_workspace(c)):
        r = _run(c, headers, "email.send", {"inbox_id": "inb_test", "to": ["Jane <jane@acme.com>"],
                                             "subject": "Hi", "text": "Hello"}, "0.05")
        assert r.status_code == 403, r.text
        e = r.json()["error"]
        assert e["code"] == "opted_out" and "every workspace" in e["message"]
        run = c.get(f"/v1/runs/{e['details']['run_id']}", headers=headers).json()
        assert run["status"] == "blocked" and float(run["billing"]["charged"]) == 0
        assert run["controls"][0]["control"] == "privacy_opt_out"
    li = _run(c, h, "linkedin.message", {"profile_url": "https://linkedin.com/in/jane-doe/", "text": "hi"}, "0.05")
    assert li.status_code == 403 and li.json()["error"]["code"] == "opted_out"
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before
    ok = _run(c, h, "email.send", {"inbox_id": "inb_test", "to": ["joe@acme.com"], "subject": "Hi", "text": "Hello"}, "0.05")
    assert ok.status_code == 200, ok.text


def test_a_row_ties_another_channel_to_the_opted_out_person(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    assert c.post("/v1/features", headers=h, json={"tables": True}).status_code == 200
    c.post("/v1/tables/leads/rows", headers=h, json={"rows": [
        {"email": "jane@acme.com", "linkedin_url": "https://www.linkedin.com/in/jane-doe"}]})
    db = _db()
    optouts.add(db, [("email", "jane@acme.com")], source="operator")
    db.close()
    li = _run(c, h, "linkedin.message", {"profile_url": "https://linkedin.com/in/jane-doe/", "text": "hi"}, "0.05")
    assert li.status_code == 403 and li.json()["error"]["code"] == "opted_out"


def test_a_lookup_about_someone_who_opted_out_runs_nothing_and_charges_nothing(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    _opt_out(c, "jane@acme.com")
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    r = _run(c, h, "contact.verify", {"email": "Jane@Acme.com"})
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["status"] == "no_match" and "opted out" in run["error"]["message"]
    db = _db()
    assert db.query(ProviderAttempt).filter_by(run_id=run["run_id"]).count() == 0
    db.close()
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before


def test_an_answer_that_is_an_opted_out_person_becomes_a_free_miss(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    _opt_out(c, "jane.doe@acme.com")
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    run = _run(c, h, "contact.find", {"first_name": "Jane", "last_name": "Doe", "company_domain": "acme.com"}).json()
    assert run["status"] == "no_match" and run.get("result") in (None, {})
    assert "opted out" in run["error"]["message"]
    db = _db()
    assert db.query(ProviderAttempt).filter_by(run_id=run["run_id"]).count() == 1
    db.close()
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before
    other = _run(c, h, "contact.find", {"first_name": "Joe", "last_name": "Bloggs", "company_domain": "acme.com"}).json()
    assert other["status"] == "succeeded" and other["result"]["email"] == "joe.bloggs@acme.com"


def test_people_lists_drop_people_who_opted_out(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    _opt_out(c, "someone@example.org", "https://www.linkedin.com/in/simulated-2")
    run = _run(c, h, "people.search", {"titles": ["ceo"], "limit": 3}).json()
    assert run["status"] == "succeeded"
    urls = [p["linkedin_url"] for p in run["result"]["people"]]
    assert "https://www.linkedin.com/in/simulated-2" not in urls and len(urls) == 2
    assert run["result"]["opted_out_removed"] == 1


def test_confirming_deletes_what_every_workspace_holds(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    other = _second_workspace(c)
    assert c.post("/v1/features", headers=h, json={"tables": True}).status_code == 200
    c.post("/v1/tables/leads/rows", headers=h, json={"rows": [
        {"email": "jane.doe@acme.com", "company": "Acme"}, {"email": "joe@acme.com"}]})
    found = _run(c, other, "contact.find", {"first_name": "Jane", "last_name": "Doe", "company_domain": "acme.com"}).json()
    assert found["status"] == "succeeded"
    listed = _run(c, other, "people.search", {"titles": ["ceo"], "limit": 3}).json()

    db = _db()
    report = optouts.purge(db, [("email", "jane.doe@acme.com"), ("linkedin", "in/simulated-1")])
    assert report["rows"] == 1 and report["runs"] == 2 and len(report["workspaces"]) == 2
    assert db.query(DataRow).count() == 2
    db.close()

    _, done = _opt_out(c, "jane.doe@acme.com", "https://www.linkedin.com/in/simulated-1")
    assert done["removed"] == {"rows": 1, "runs": 2}
    rows = c.get("/v1/tables/leads/rows", headers=h).json()["rows"]
    assert [r["data"]["email"] for r in rows] == ["joe@acme.com"]
    assert c.get("/v1/tables", headers=h).json()["items"][0]["rows"] == 1
    db = _db()
    redacted = db.get(ApiRun, found["run_id"])
    assert redacted.result == optouts.REDACTED and redacted.input == optouts.REDACTED
    people = db.get(ApiRun, listed["run_id"]).result["people"]
    assert len(people) == 2 and all("simulated-1" not in p["linkedin_url"] for p in people)
    db.close()


