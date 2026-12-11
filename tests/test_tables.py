
import json

import pytest

from app import tables as tables_mod
from app.models import ApiRun, DataRow, Touch
from tests.test_mcp import payload_of, tool


def _db():
    from app.db import SessionLocal
    return SessionLocal()


@pytest.fixture()
def ws(signed_up):
    r = signed_up["client"].get("/v1/features", headers=signed_up["headers"])
    assert r.status_code == 200 and r.json()["tables"]["enabled"] is True, r.text
    return signed_up


def _send(c, h, to, *, record=None, **extra):
    body = {"capability": "email.send",
            "input": {"inbox_id": "inb_test", "to": to if isinstance(to, list) else [to], "subject": "Hi",
                      "text": "Hello", **extra.pop("input", {})},
            "routing": {"max_cost": "0.05", **extra.pop("routing", {})}, **extra}
    if record is not None:
        body["record"] = record
    return c.post("/v1/run", json=body, headers=h)



def test_first_write_creates_the_table_and_rows_merge_by_identity(ws):
    c, h = ws["client"], ws["headers"]
    r = c.post("/v1/tables/Skincare Créateurs FR/rows", headers=h, json={
        "description": "French skincare creators", "rows": [
            {"name": "Jane Doe", "email": "Jane@Acme.com", "followers": 22000},
            {"platform": "instagram", "handle": "@bob.fit", "followers": "9000"},
            {"platform": "tiktok", "handle": "bob.fit", "followers": 51000},
            {"name": "Nobody"}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["table"] == "skincare-createurs-fr" and body["created"] is True
    assert body["inserted"] == 3 and len(body["refused"]) == 1 and body["refused"][0]["index"] == 3
    assert set(body["keys"]["inserted"]) == {"jane@acme.com", "instagram:bob.fit", "tiktok:bob.fit"}

    r = c.post("/v1/tables/skincare-createurs-fr/rows", headers=h, json={"rows": [
        {"email": "jane@acme.com", "linkedin_url": "https://www.linkedin.com/in/jane-doe/", "title": "Founder",
         "followers": None}]})
    assert r.json()["updated"] == 1 and r.json()["inserted"] == 0
    r = c.post("/v1/tables/skincare-createurs-fr/rows", headers=h, json={"rows": [
        {"linkedin_url": "linkedin.com/in/jane-doe", "city": "Lyon", "status": "qualified"}]})
    assert r.json()["updated"] == 1, r.text
    rows = c.post("/v1/tables/skincare-createurs-fr/rows/query", headers=h,
                  json={"where": {"email": "jane@acme.com"}}).json()["rows"]
    assert len(rows) == 1
    jane = rows[0]
    assert jane["data"]["followers"] == 22000 and jane["data"]["title"] == "Founder" and jane["data"]["city"] == "Lyon"
    assert jane["status"] == "qualified" and jane["key"] == "jane@acme.com"

    c.post("/v1/tables/skincare-createurs-fr/rows", headers=h,
           json={"mode": "replace", "rows": [{"email": "jane@acme.com", "name": "Jane"}]})
    jane = c.post("/v1/tables/skincare-createurs-fr/rows/query", headers=h,
                  json={"where": {"email": "jane@acme.com"}}).json()["rows"][0]
    assert jane["data"] == {"email": "jane@acme.com", "name": "Jane"}

    listing = c.get("/v1/tables", headers=h).json()
    assert listing["count"] == 1 and listing["items"][0]["rows"] == 3
    assert listing["items"][0]["description"] == "French skincare creators"
    assert listing["quota"]["plan"] == "pay_per_call"


def test_two_identities_pointing_at_two_rows_is_a_conflict_not_a_merge(ws):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/leads/rows", headers=h, json={"rows": [
        {"email": "a@acme.com"}, {"linkedin_url": "https://linkedin.com/in/aaa"}]})
    r = c.post("/v1/tables/leads/rows", headers=h, json={"rows": [
        {"email": "a@acme.com", "linkedin_url": "https://linkedin.com/in/aaa"}]}).json()
    assert r["conflicts"] == [{"index": 0, "keys": ["a@acme.com", "in/aaa"]}] and r["updated"] == 0


def test_also_in_reports_people_other_tables_already_hold(ws):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/campaign-a/rows", headers=h, json={"rows": [
        {"email": "x@a.com", "status": "sent_j0"}, {"email": "y@a.com"}]})
    db = _db()
    row = db.query(DataRow).filter_by(key="x@a.com").one()
    row.touches = 1
    db.commit(); db.close()
    r = c.post("/v1/tables/campaign-b/rows", headers=h, json={"rows": [
        {"email": "x@a.com"}, {"email": "y@a.com"}, {"email": "z@a.com"}]}).json()
    assert r["also_in"] == [{"table": "campaign-a", "count": 2, "by_status": {"sent_j0": 1, "new": 1}, "contacted": 1}]
    assert any("already in 'campaign-a', 1 of them contacted" in hint for hint in r["hints"])


def test_filters_order_projection_and_pages(ws):
    c, h = ws["client"], ws["headers"]
    rows = [{"email": f"p{i}@x.com", "followers": i * 1000, "score": str(i), "tags": ["a"] if i % 2 else [],
             "profile": {"followers": i * 1000}, "bio": f"Skincare lover {i}" if i < 3 else "Fitness"}
            for i in range(1, 7)]
    rows.append({"email": "odd@x.com", "followers": "n/a"})
    c.post("/v1/tables/f/rows", headers=h, json={"rows": rows})

    def q(**body):
        r = c.post("/v1/tables/f/rows/query", headers=h, json=body)
        assert r.status_code == 200, r.text
        return r.json()

    assert q(where={"followers": {"gte": 4000}})["total"] == 3
    assert q(where={"score": {"gt": 4}})["total"] == 2
    assert q(where={"profile.followers": {"lt": 2500}})["total"] == 2
    assert q(where={"bio": {"contains": "skincare"}})["total"] == 2
    assert q(where={"tags": {"empty": True}})["total"] == 4
    assert q(where={"email": {"in": ["p1@x.com", "p2@x.com"]}})["total"] == 2
    assert q(where={"bio": {"ne": "Fitness"}})["total"] == 3
    assert q(where={"phone": {"exists": False}})["total"] == 7
    top = q(order="-followers", limit=2, fields=["email"])
    assert [r["data"] for r in top["rows"]] == [{"email": "p6@x.com"}, {"email": "p5@x.com"}]
    page2 = q(order="-followers", limit=2, cursor=top["next_cursor"], fields=["email"])
    assert [r["data"]["email"] for r in page2["rows"]] == ["p4@x.com", "p3@x.com"]
    bad = c.post("/v1/tables/f/rows/query", headers=h, json={"where": {"x": {"like": 1}}})
    assert bad.status_code == 400 and "Unknown operator" in bad.json()["error"]["message"]


def test_update_claims_rows_and_due_follows_next_at(ws):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/q/rows", headers=h, json={"status": "approved",
                                                 "rows": [{"email": f"r{i}@x.com"} for i in range(5)]})
    first = c.patch("/v1/tables/q/rows", headers=h, json={
        "status": "approved", "limit": 3, "if_status": "approved", "set": {"status": "sending"}}).json()
    assert first["updated"] == 3 and first["skipped"] == 0
    keys = [r["key"] for r in first["rows"]] + ["r3@x.com"]
    second = c.patch("/v1/tables/q/rows", headers=h, json={
        "keys": keys, "if_status": "approved", "set": {"status": "sending"}}).json()
    assert second["updated"] == 1 and second["skipped"] == 3 and second["rows"][0]["key"] == "r3@x.com"

    c.patch("/v1/tables/q/rows", headers=h, json={"keys": ["r0@x.com"], "set": {"next_at": "-1h", "note": "x"}})
    c.patch("/v1/tables/q/rows", headers=h, json={"keys": ["r1@x.com"], "set": {"next_at": "+4d"}})
    due = c.get("/v1/tables/q/rows?due=true", headers=h).json()
    assert [r["key"] for r in due["rows"]] == ["r0@x.com"]
    c.patch("/v1/tables/q/rows", headers=h, json={"keys": ["r0@x.com"], "set": {"note": None}})
    r0 = c.post("/v1/tables/q/rows/query", headers=h, json={"where": {"email": "r0@x.com"}}).json()["rows"][0]
    assert "note" not in r0["data"]
    assert c.patch("/v1/tables/q/rows", headers=h, json={"status": "new", "set": {"status": "x"}}).status_code == 400


def test_delete_drop_isolation_and_csv_round_trip(ws, client):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/d/rows", headers=h, json={"rows": [
        {"email": "a@x.com", "name": "A", "meta": {"k": 1}}, {"email": "b@x.com", "name": "B, Jr"}]})
    csv_text = c.get("/v1/tables/d/export.csv", headers=h).text
    assert csv_text.splitlines()[0] == "key,status,next_at,touches,last_touch_at,email,name,meta"
    assert '"{""k"": 1}"' in csv_text and '"B, Jr"' in csv_text
    imported = c.post("/v1/tables/d-copy/import?status=imported", headers={**h, "content-type": "text/csv"},
                      content=csv_text.encode()).json()
    assert imported["inserted"] == 2 and imported["created"] is True
    copy = c.get("/v1/tables/d-copy/rows", headers=h).json()["rows"]
    assert {r["status"] for r in copy} == {"new"} and copy[0]["data"]["meta"] == {"k": 1}
    fresh = c.post("/v1/tables/d-new/import?status=imported", headers={**h, "content-type": "text/csv"},
                   content=b"email,name\nc@x.com,C\n").json()
    assert fresh["inserted"] == 1
    assert c.get("/v1/tables/d-new/rows", headers=h).json()["rows"][0]["status"] == "imported"

    other = c.post("/v1/dev/signup", json={"email": "other@example.com", "organization_name": "Other"}).json()
    oh = {"Authorization": f"Bearer {other['api_key']}"}
    assert c.get("/v1/tables", headers=oh).json()["count"] == 0
    assert c.get("/v1/tables/d/rows", headers=oh).status_code == 404

    assert c.delete("/v1/tables/d/rows/a@x.com", headers=h).json()["deleted"] == 1
    assert c.post("/v1/tables/d/rows/delete", headers=h, json={"status": "new"}).status_code == 400
    assert c.delete("/v1/tables/d", headers=h).status_code == 400
    assert c.delete("/v1/tables/d?confirm=true", headers=h).json() == {"dropped": "d", "rows_deleted": 1}


def test_quota_refuses_rows_past_the_plan(ws, monkeypatch):
    from app import tables as live_tables
    c, h = ws["client"], ws["headers"]
    monkeypatch.setitem(live_tables.QUOTAS, None, (2, 20))
    r = c.post("/v1/tables/small/rows", headers=h, json={"rows": [{"email": f"{i}@x.com"} for i in range(3)]})
    assert r.status_code == 413 and "monthly plan" in r.json()["error"]["message"]
    assert c.get("/v1/tables/small", headers=h).json()["rows"] == 0



def test_suppression_blocks_a_send_on_every_channel_a_row_ties_together(ws):
    c, h = ws["client"], ws["headers"]
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    c.post("/v1/tables/leads/rows", headers=h, json={"rows": [
        {"email": "jane@acme.com", "linkedin_url": "https://www.linkedin.com/in/jane-doe"}]})
    added = c.post("/v1/suppressions", headers=h, json={"subjects": ["jane@acme.com", "spam.io", "nope"],
                                                        "reason": "unsubscribe"}).json()
    assert [a["kind"] for a in added["added"]] == ["email", "domain"] and added["invalid"][0]["subject"] == "nope"

    r = _send(c, h, "Jane <jane@acme.com>")
    assert r.status_code == 403, r.text
    e = r.json()["error"]
    assert e["code"] == "suppressed" and "unsubscribe" in e["message"] and e["details"]["run_id"].startswith("run_")
    run = c.get(f"/v1/runs/{e['details']['run_id']}", headers=h).json()
    assert run["status"] == "blocked" and float(run["billing"]["charged"]) == 0
    assert run["controls"] == [{"control": "suppression_list", "manage": "/v1/suppressions"}]

    assert _send(c, h, "ceo@spam.io").json()["error"]["code"] == "suppressed"
    li = c.post("/v1/run", headers=h, json={"capability": "linkedin.message", "routing": {"max_cost": "0.05"},
                                            "input": {"profile_url": "https://linkedin.com/in/jane-doe/", "text": "hi"}})
    assert li.status_code == 403 and li.json()["error"]["code"] == "suppressed"
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before

    rows = c.get("/v1/tables/leads/rows", headers=h).json()["rows"]
    assert rows[0]["suppressed"] is True
    listed = c.get("/v1/suppressions", headers=h).json()
    assert listed["total"] == 2
    assert c.post("/v1/suppressions/remove", headers=h, json={"subjects": ["jane@acme.com"]}).json()["removed"] == ["jane@acme.com"]
    assert _send(c, h, "jane@acme.com").status_code == 200


def test_repeat_first_touch_is_blocked_replies_and_own_addresses_pass(ws):
    c, h = ws["client"], ws["headers"]
    first = _send(c, h, "sam@acme.com")
    assert first.status_code == 200 and first.json()["status"] == "succeeded", first.text
    again = _send(c, h, "SAM@acme.com")
    assert again.status_code == 409 and again.json()["error"]["code"] == "repeat_touch"
    assert first.json()["run_id"] in again.json()["error"]["message"]
    assert _send(c, h, "sam@acme.com", input={"in_reply_to": "msg_1"}).status_code == 200
    assert _send(c, h, "sam@acme.com", routing={"allow_repeat": True}).status_code == 200
    assert _send(c, h, "dev@example.com").status_code == 200
    assert _send(c, h, "dev@example.com").status_code == 200
    assert c.get("/v1/outbound-guard", headers=h).json()["repeat_touch_days"] == 30
    assert c.post("/v1/outbound-guard", headers=h, json={"repeat_touch_days": 0}).json()["enabled"] is False
    assert _send(c, h, "sam@acme.com").status_code == 200
    db = _db()
    assert db.query(Touch).filter_by(value="sam@acme.com").count() == 4
    db.close()


def test_record_links_a_send_to_its_row(ws):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/camp/rows", headers=h, json={"status": "approved", "rows": [
        {"email": "lee@acme.com", "first_name": "Lee"}]})
    missing = _send(c, h, "lee@acme.com", record={"table": "camp", "key": "nobody@acme.com"})
    assert missing.status_code == 400 and "No row" in missing.json()["error"]["message"]

    r = _send(c, h, "lee@acme.com", idempotency_key="camp:lee@acme.com:j0", record={
        "table": "camp", "key": "lee@acme.com", "set": {"status": "sent_j0", "next_at": "+4d"},
        "save": {"message_id": "j0_message_id", "thread_id": "j0_thread_id"}})
    assert r.status_code == 200, r.text
    assert r.json()["table"]["record"]["applied"] is True
    row = c.post("/v1/tables/camp/rows/query", headers=h, json={"where": {"email": "lee@acme.com"}}).json()["rows"][0]
    assert row["status"] == "sent_j0" and row["touches"] == 1 and row["last_touch_channel"] == "email"
    assert row["data"]["j0_message_id"].startswith("msg_") and row["next_at"] is not None
    assert "email.send" not in row.get("saved", [])
    assert c.get("/v1/tables/camp/rows?due=true", headers=h).json()["count"] == 0


def test_into_lands_people_and_authors_as_rows_without_resetting_status(ws):
    c, h = ws["client"], ws["headers"]
    r = c.post("/v1/run", headers=h, json={
        "capability": "people.search", "input": {"query": "head of sales", "limit": 3},
        "routing": {"max_cost": "0.50"}, "into": {"table": "sales-heads", "status": "found",
                                                  "description": "Heads of sales, Lyon"}})
    assert r.status_code == 200, r.text
    outcome = r.json()["table"]["into"]
    assert outcome["inserted"] == 3 and outcome["created"] is True
    c.patch("/v1/tables/sales-heads/rows", headers=h, json={"keys": ["https://www.linkedin.com/in/simulated-1"],
                                                            "set": {"status": "messaged"}})
    again = c.post("/v1/run", headers=h, json={
        "capability": "people.search", "input": {"query": "head of sales", "limit": 3},
        "routing": {"max_cost": "0.50"}, "into": {"table": "sales-heads", "status": "found"}}).json()
    assert again["table"]["into"]["inserted"] == 0
    statuses = {row["key"]: row["status"] for row in c.get("/v1/tables/sales-heads/rows", headers=h).json()["rows"]}
    assert statuses["in/simulated-1"] == "messaged" and statuses["in/simulated-2"] == "found"
    described = c.get("/v1/tables/sales-heads", headers=h).json()
    assert described["description"] == "Heads of sales, Lyon" and described["by_status"] == {"messaged": 1, "found": 2}

    posts = c.post("/v1/run", headers=h, json={
        "capability": "social.search", "input": {"platform": "instagram", "query": "skincare", "limit": 3},
        "routing": {"max_cost": "0.50"}, "into": {"table": "creators"}}).json()
    assert posts["table"]["into"]["records"] == 1
    creator = c.get("/v1/tables/creators/rows", headers=h).json()["rows"][0]
    assert creator["key"] == "instagram:someone" and len(creator["data"]["signals"]) == 3
    bad = c.post("/v1/run", headers=h, json={"capability": "contact.find", "routing": {"max_cost": "0.10"},
                                             "input": {"first_name": "A", "last_name": "B", "company_domain": "x.com"},
                                             "into": {"table": "t"}})
    assert bad.status_code == 400 and "into takes a list result" in bad.json()["error"]["message"]


def test_authors_are_keyed_by_platform_and_merged_across_posts():
    run = ApiRun(capability="social.search", input={"platform": "tiktok", "query": "serum"}, result={"posts": [
        {"author": "Jane Doe", "author_handle": "janedoe", "author_url": "https://www.tiktok.com/@janedoe",
         "text": "My serum routine", "url": "https://www.tiktok.com/@janedoe/video/1", "author_followers": 51000},
        {"author": "janedoe", "text": "Day 2", "url": "https://www.tiktok.com/@janedoe/video/2"},
        {"author": "Someone Else", "text": "no handle"},
    ]})
    rows = tables_mod.into_rows(run)
    assert rows == [{"platform": "tiktok", "handle": "janedoe", "name": "Jane Doe",
                     "profile_url": "https://www.tiktok.com/@janedoe", "followers": 51000,
                     "signals": [{"text": "My serum routine", "url": "https://www.tiktok.com/@janedoe/video/1"},
                                 {"text": "Day 2", "url": "https://www.tiktok.com/@janedoe/video/2"}]}]
    assert tables_mod.identities(rows[0])[0] == ("handle", "tiktok:janedoe")
    assert tables_mod.handle_from_url("https://www.instagram.com/p/C123/") is None


_POST = "urn:li:activity:7532775562478669824"
_LI_COMMENTS = [
    {"id": "7533212062580133888", "commentary": "startup", "commentaryAttributes": [],
     "linkedinUrl": f"https://www.linkedin.com/feed/update/{_POST}?commentUrn=1",
     "createdAt": "2026-11-30T16:55:16.032Z", "createdAtTimestamp": 1796057716032,
     "engagement": {"likes": 0, "comments": 1, "shares": 0, "reactions": []},
     "postId": _POST, "pinned": False, "contributed": False, "edited": False,
     "actor": {"id": "ACoAAAX7YvUB7mqpi9ZnLRxjoeqyV8w2xAadEoY", "type": "profile", "name": "Jane Doe",
               "linkedinUrl": "https://www.linkedin.com/in/janedoe",
               "position": "VP Sales at Acme | Building with AI every day",
               "pictureUrl": "https://media.licdn.com/dms/image/1", "author": False},
     "replies": [{"id": "7533214660775510016", "commentary": "Sent to your DMs.",
                  "actor": {"type": "profile", "name": "Post Author", "author": True,
                            "linkedinUrl": "https://www.linkedin.com/in/post-author"}}],
     "query": {"post": "https://www.linkedin.com/posts/post-author_x-activity-7532775562478669824-wamC"},
     "_meta": {"pagination": {"totalElements": 78, "totalPages": 2, "pageNumber": 1, "pageSize": 50}}},
    {"id": "7533286508091383809", "commentary": "STARTUP", "commentaryAttributes": [],
     "linkedinUrl": f"https://www.linkedin.com/feed/update/{_POST}?commentUrn=2",
     "createdAt": "2026-11-30T21:51:05.224Z", "engagement": {"likes": 2, "comments": 0, "shares": 0, "reactions": []},
     "postId": _POST, "actor": {"id": "ACoAAB", "type": "profile", "name": "Karel Lucas",
                                "linkedinUrl": "https://www.linkedin.com/in/ACoAAB0x9Lucas",
                                "position": "Founder, Lucas Labs", "author": False}},
    {"id": "7533300000000000000", "commentary": "Me too", "createdAt": "2026-11-30T22:00:00.000Z",
     "linkedinUrl": f"https://www.linkedin.com/feed/update/{_POST}?commentUrn=3",
     "engagement": {"likes": 0, "comments": 0, "shares": 0, "reactions": []},
     "postId": _POST, "actor": {"id": "ACoAAAX7YvUB7mqpi9ZnLRxjoeqyV8w2xAadEoY", "type": "profile", "name": "Jane Doe",
                                "linkedinUrl": "https://www.linkedin.com/in/janedoe",
                                "position": "VP Sales at Acme | Building with AI every day"}},
    {"id": "7533300000000000001", "commentary": "Great post", "createdAt": "2026-11-30T23:00:00.000Z",
     "linkedinUrl": f"https://www.linkedin.com/feed/update/{_POST}?commentUrn=4",
     "postId": _POST, "actor": {"id": "1234", "type": "company", "name": "Acme",
                                "linkedinUrl": "https://www.linkedin.com/company/acme-hq/", "position": "12,000 followers"}},
]


def test_linkedin_comment_authors_land_with_name_url_and_headline(ws):
    from app import tables
    from app.adapters.apify import ApifyAdapter
    from app.adapters.base import RawProviderResponse

    url = "https://www.linkedin.com/posts/post-author_x-activity-7532775562478669824-wamC"
    result = ApifyAdapter(0).normalize("social.comments", RawProviderResponse(
        status_code=200, payload={"items": _LI_COMMENTS}, duration_ms=10))
    first = result["comments"][0]
    assert first["author_headline"] == "VP Sales at Acme | Building with AI every day"
    assert first["likes"] == 0 and first["replies"] == 1 and result["comments"][1]["likes"] == 2

    run = ApiRun(id="run_li_comments", organization_id=ws["org"], capability="social.comments",
                 input={"url": url, "platform": "linkedin", "limit": 50}, result=result, status="succeeded")
    rows = tables.into_rows(run)
    assert [r["linkedin_url"] for r in rows] == ["https://www.linkedin.com/in/janedoe",
                                                "https://www.linkedin.com/in/ACoAAB0x9Lucas"]
    jane = rows[0]
    assert jane["name"] == "Jane Doe" and jane["headline"] == "VP Sales at Acme | Building with AI every day"
    assert jane["profile_url"] == "https://www.linkedin.com/in/janedoe" and len(jane["signals"]) == 2
    assert tables.identities(jane)[0] == ("linkedin", "in/janedoe")

    db = _db()
    try:
        outcome = tables.apply_into(db, run, {"table": "post-commenters", "status": "new"})
    finally:
        db.close()
    assert outcome["records"] == 2 and outcome["inserted"] == 2 and outcome["refused"] == 0, outcome
    landed = {r["key"]: r for r in ws["client"].get("/v1/tables/post-commenters/rows", headers=ws["headers"]).json()["rows"]}
    assert set(landed) == {"in/janedoe", "in/acoaab0x9lucas"}
    lucas = landed["in/acoaab0x9lucas"]["data"]
    assert lucas["name"] == "Karel Lucas" and lucas["headline"] == "Founder, Lucas Labs"
    assert lucas["linkedin_url"] == "https://www.linkedin.com/in/ACoAAB0x9Lucas"
    assert landed["in/janedoe"]["status"] == "new"




def test_history_reports_rows_and_suppression(ws):
    c, h = ws["client"], ws["headers"]
    c.post("/v1/tables/leads/rows", headers=h, json={"rows": [{"email": "kim@acme.com", "status": "sent_j0"}]})
    c.post("/v1/suppressions", headers=h, json={"subjects": ["kim@acme.com"], "reason": "not_interested"})
    out = c.get("/v1/history", headers=h, params={"q": "kim@acme.com"}).json()
    assert out["rows"][0]["table"] == "leads" and out["rows"][0]["status"] == "sent_j0"
    assert out["suppressed"]["reason"] == "not_interested" and out["hints"][0].startswith("Suppressed")
    many = c.post("/v1/history", headers=h, json={"subjects": ["kim@acme.com", "new@acme.com"]}).json()["items"]
    assert many[0]["in_tables"] == ["leads (sent_j0)"] and many[0]["suppressed"] is True
    assert many[1]["in_tables"] == [] and many[1]["suppressed"] is False



def test_mcp_tables_tools_and_a_batch_that_skips_suppressed_items(ws):
    c, h = ws["client"], ws["headers"]
    empty = payload_of(tool(c, "tables", {}, headers=h))
    assert empty["count"] == 0 and "first upsert" in empty["hints"][0]
    up = payload_of(tool(c, "table_write", {"action": "upsert", "table": "mcp-leads", "status": "approved",
                                            "description": "MCP test", "rows": [
                                                {"email": "a@acme.com"}, {"email": "b@acme.com"}, {"email": "c@acme.com"}]}, headers=h))
    assert up["inserted"] == 3 and up["created"] is True
    described = payload_of(tool(c, "tables", {"table": "mcp-leads"}, headers=h))
    assert described["by_status"] == {"approved": 3} and len(described["sample"]) == 3
    queried = payload_of(tool(c, "tables", {"table": "mcp-leads", "where": {"email": "b@acme.com"}}, headers=h))
    assert queried["total"] == 1
    sup = payload_of(tool(c, "table_write", {"action": "suppress", "subjects": ["b@acme.com"], "reason": "bounce"}, headers=h))
    assert sup["added"] == [{"kind": "email", "value": "b@acme.com"}]
    assert payload_of(tool(c, "tables", {"suppressions": True}, headers=h))["total"] == 1

    batch = payload_of(tool(c, "batch_run", {
        "capability": "email.send", "max_cost": "0.05", "max_total_cost": "0.20", "idempotency_key": "mcp-batch-1",
        "inputs": [{"inbox_id": "inb_test", "to": [x], "subject": "Hi", "text": "Hello"}
                   for x in ("a@acme.com", "b@acme.com", "c@acme.com")],
        "record": {"table": "mcp-leads", "keys": ["a@acme.com", "b@acme.com", "c@acme.com"],
                   "set": {"status": "sent_j0", "next_at": "+4d"}}}, headers=h))
    assert batch["counts"] == {"succeeded": 2, "blocked": 1}, batch
    blocked = next(i for i in batch["items"] if i["status"] == "blocked")
    assert blocked["error"]["code"] == "suppressed"
    statuses = {r["key"]: r["status"] for r in payload_of(tool(c, "tables", {"table": "mcp-leads", "query": True}, headers=h))["rows"]}
    assert statuses == {"a@acme.com": "sent_j0", "b@acme.com": "approved", "c@acme.com": "sent_j0"}

    bad_keys = tool(c, "batch_run", {"capability": "email.send", "max_cost": "0.05", "max_total_cost": "0.10",
                                     "idempotency_key": "mcp-batch-2",
                                     "inputs": [{"inbox_id": "inb_test", "to": ["a@acme.com"], "text": "x"}],
                                     "record": {"table": "mcp-leads", "keys": ["ghost@acme.com"]}}, headers=h)
    assert bad_keys.get("isError") and "name no row" in payload_of(bad_keys)["error"]["message"]

    claimed = payload_of(tool(c, "table_write", {"action": "update", "table": "mcp-leads", "status": "sent_j0",
                                                 "limit": 10, "if_status": "sent_j0",
                                                 "set": {"status": "sent_j4"}}, headers=h))
    assert claimed["updated"] == 2
    dropped = tool(c, "table_write", {"action": "drop", "table": "mcp-leads"}, headers=h)
    assert dropped.get("isError") and "confirm" in payload_of(dropped)["error"]["message"]
    assert payload_of(tool(c, "table_write", {"action": "drop", "table": "mcp-leads", "confirm": True},
                           headers=h))["rows_deleted"] == 3
    tools = {t["name"] for t in c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1,
                                                                "method": "tools/list"}).json()["result"]["tools"]}
    assert {"tables", "table_write"} <= tools
    assert json.dumps(sup)





def test_the_touch_backfill_indexes_every_workspace_with_sends(signed_up):
    from app import sendguard
    c, h = signed_up["client"], signed_up["headers"]
    assert _send(c, h, "sam@acme.com").status_code == 200
    db = _db()
    db.query(Touch).delete()
    db.commit()
    assert sendguard.backfill(db) == {signed_up["org"]: 1}
    assert sendguard.backfill(db, apply=True) == {signed_up["org"]: 1}
    assert sendguard.backfill(db, apply=True) == {}
    db.close()
    assert _send(c, h, "sam@acme.com").json()["error"]["code"] == "repeat_touch"
