
import json

from app import watch as watch_mod
from app.models import ApiRun, Watch
from tests.test_mcp import payload_of, tool


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def test_first_run_keys_every_record_and_refresh_reports_only_changes(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/watch", json={"name": "Acme postings", "capability": "company.jobs",
                                  "input": {"company": "Acme", "limit": 5}, "routing": {"max_cost": "0.20"}}, headers=h)
    assert r.status_code == 201, r.text
    body = r.json()
    w = body["watch"]
    assert w["records"] == 3 and w["runs"] == 1 and w["key_field"] == "url" and w["name"] == "Acme postings"
    assert body["run"]["status"] == "succeeded" and "result" not in body["run"]
    assert body["changes"]["counts"] == {"records": 3, "new": 3, "changed": 0, "removed": 0, "unchanged": 0}
    assert len(body["changes"]["new"]) == 3 and body["changes"]["new"][0]["url"].startswith("https://jobs.example.com/")

    r = c.post(f"/v1/watch/{w['watch_id']}/refresh", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["watch"]["runs"] == 2
    assert body["changes"]["counts"] == {"records": 3, "new": 0, "changed": 0, "removed": 0, "unchanged": 3}
    assert body["changes"]["new"] == [] and body["changes"]["changed"] == []
    assert body["run"]["billing"]["charged"] == r.json()["run"]["billing"]["charged"]

    db = _db()
    row = db.get(Watch, w["watch_id"])
    prints = dict(row.fingerprints)
    keys = sorted(prints)
    prints[keys[0]] = "stale"
    del prints[keys[1]]
    prints["https://jobs.example.com/gone"] = "x"
    row.fingerprints = prints
    db.commit(); db.close()
    body = c.post(f"/v1/watch/{w['watch_id']}/refresh", headers=h).json()
    counts = body["changes"]["counts"]
    assert (counts["new"], counts["changed"], counts["removed"], counts["unchanged"]) == (1, 1, 1, 1)
    assert body["changes"]["removed"] == ["https://jobs.example.com/gone"]
    assert body["changes"]["changed"][0]["url"] == keys[0] and body["changes"]["new"][0]["url"] == keys[1]

    items = c.get("/v1/watch", headers=h).json()["items"]
    assert [i["watch_id"] for i in items] == [w["watch_id"]] and items[0]["last_changes"]["changed"] == 1
    detail = c.get(f"/v1/watch/{w['watch_id']}", headers=h).json()
    assert detail["changes"]["counts"] == counts and detail["watch"]["runs"] == 3

    assert c.delete(f"/v1/watch/{w['watch_id']}", headers=h).json() == {"deleted": w["watch_id"]}
    assert c.get(f"/v1/watch/{w['watch_id']}", headers=h).status_code == 404


def test_watch_needs_a_capability_or_a_pinned_raw_endpoint(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    assert c.post("/v1/watch", json={"input": {"x": 1}}, headers=h).status_code == 400
    assert c.post("/v1/watch", json={"endpoint": "/search", "input": {}}, headers=h).status_code == 400


def test_mcp_watch_tools_mirror_the_endpoints(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    created = payload_of(tool(c, "watch", {"name": "people at Acme", "capability": "people.search",
                                            "input": {"query": "program manager", "companies": ["Acme"], "limit": 3},
                                            "max_cost": "0.50"}, headers=h))
    wid = created["watch"]["watch_id"]
    assert created["watch"]["key_field"] == "linkedin_url" and created["changes"]["counts"]["new"] == 3
    refreshed = payload_of(tool(c, "watch", {"watch_id": wid}, headers=h))
    assert refreshed["changes"]["counts"]["new"] == 0 and refreshed["watch"]["runs"] == 2
    listed = payload_of(tool(c, "watches", {}, headers=h))
    assert [i["watch_id"] for i in listed["items"]] == [wid]
    one = payload_of(tool(c, "watches", {"watch_id": wid}, headers=h))
    assert one["changes"]["counts"]["unchanged"] == 3
    assert c.delete(f"/v1/watch/{wid}", headers=h).json() == {"deleted": wid}


def _raw_run(provider, endpoint, data):
    r = ApiRun(organization_id="org_x", provider=provider, endpoint=endpoint, status="succeeded")
    r.result = {"provider": provider, "endpoint": endpoint, "http_status": 200, "raw": True, "data": data}
    return r


def test_records_and_keys_on_provider_shapes():
    usajobs = _raw_run("usajobs", "/search", {"SearchResult": {"SearchResultCountAll": 2, "SearchResultItems": [
        {"MatchedObjectId": "812345", "MatchedObjectDescriptor": {"PositionTitle": "Program Manager", "PositionURI": "https://www.usajobs.gov/job/812345"}},
        {"MatchedObjectId": "812346", "MatchedObjectDescriptor": {"PositionTitle": "Contract Specialist", "PositionURI": "https://www.usajobs.gov/job/812346"}}]}})
    recs = watch_mod.records(usajobs)
    assert len(recs) == 2 and watch_mod.record_key(recs[0]) == ("PositionURI", "https://www.usajobs.gov/job/812345")

    historic = _raw_run("usajobs", "/historicjoa", {"paging": {"metadata": {"totalCount": 1}},
                                                     "data": [{"usajobsControlNumber": 700, "positionTitle": "Engineer"}]})
    assert watch_mod.record_key(watch_mod.records(historic)[0]) == ("usajobsControlNumber", "700")

    awards = _raw_run("usaspending", "/search/spending_by_award/", {"results": [
        {"Award ID": "N0003922F3000", "Recipient Name": "Booz Allen", "generated_internal_id": "CONT_AWD_N0003922F3000_9700"}]})
    assert watch_mod.record_key(watch_mod.records(awards)[0]) == ("generated_internal_id", "cont_awd_n0003922f3000_9700")

    unknown = _raw_run("apollo", "/people/search", {"people": [{"id": "p1", "name": "A"}, {"id": "p2", "name": "B"}], "pagination": {"page": 1}})
    assert [watch_mod.record_key(r)[1] for r in watch_mod.records(unknown)] == ["p1", "p2"]

    single = ApiRun(organization_id="org_x", capability="contact.find", status="succeeded")
    single.result = {"email": "a@b.co", "status": "valid"}
    assert watch_mod.records(single) == []


def test_comments_on_one_video_stay_separate_records():
    from app.adapters.apify import _comment_row
    video = "https://www.tiktok.com/@acme/video/7300000000000000001"
    tiktok = [_comment_row({"cid": "7301", "text": "love it", "uniqueId": "ana", "diggCount": 3, "videoWebUrl": video,
                            "createTimeISO": "2026-11-08T10:00:00.000Z"}),
              _comment_row({"cid": "7302", "text": "price?", "uniqueId": "bob", "diggCount": 0, "videoWebUrl": video,
                            "createTimeISO": "2026-11-08T11:00:00.000Z"})]
    page = "https://www.youtube.com/watch?v=abc123"
    youtube = [_comment_row({"cid": "Ugx1", "comment": "great", "author": "@cat", "voteCount": 1, "pageUrl": page}),
               _comment_row({"cid": "Ugx2", "comment": "meh", "author": "@dan", "voteCount": 0, "pageUrl": page})]
    for rows in (tiktok, youtube):
        assert len({r["url"] for r in rows}) == 1
        run = ApiRun(organization_id="org_x", capability="social.comments", status="succeeded")
        run.result = {"comments": rows, "provider_items": len(rows)}
        field, prints, by_key = watch_mod._index(run)
        assert field == "id" and len(prints) == 2
        assert [by_key[k]["text"] for k in prints] == [r["text"] for r in rows]


def test_fingerprint_ignores_volatile_ranking_fields():
    a = {"url": "https://x", "title": "T", "position": 1}
    b = {"url": "https://x", "title": "T", "position": 7}
    assert watch_mod.fingerprint(a) == watch_mod.fingerprint(b)
    c = {"url": "https://x", "title": "T", "image_url": "https://cdn/i/09171559-aaaa:0"}
    d = {"url": "https://x", "title": "T", "image_url": "https://cdn/i/09171619-bbbb:0"}
    assert watch_mod.fingerprint(c) == watch_mod.fingerprint(d)
    assert watch_mod.fingerprint(a) != watch_mod.fingerprint({"url": "https://x", "title": "T2"})


def _set_input(watch_id: str, keyword: str) -> None:
    db = _db()
    row = db.get(Watch, watch_id)
    row.input = {"keyword": keyword}
    db.commit(); db.close()


def test_no_match_after_a_failed_provider_is_incomplete_and_keeps_the_records(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    created = c.post("/v1/watch", json={"name": "DIU solicitations", "capability": "seo.serp",
                                        "input": {"keyword": "diu open solicitations"},
                                        "routing": {"max_cost": "0.05"}}, headers=h).json()
    wid, known = created["watch"]["watch_id"], created["watch"]["records"]
    assert created["changes"]["status"] == "succeeded" and known > 0
    assert [s["outcome"] for s in created["changes"]["sources"]] == ["succeeded"]

    _set_input(wid, "fail:dataforseo nomatch:apify diu open solicitations")
    r = c.post(f"/v1/watch/{wid}/refresh", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run"]["status"] == "no_match" and body["run"]["billing"]["charged"] == "0"
    assert body["run"]["error"]["code"] == "no_match_partial_coverage"
    assert "dataforseo did not answer" in body["run"]["error"]["message"]
    cov = body["run"]["coverage"]
    assert cov["status"] == "partial" and cov["providers_attempted"] == ["dataforseo", "apify"]
    assert cov["providers_succeeded"] == ["apify"]
    assert [(f["provider"], f["outcome"]) for f in cov["providers_failed"]] == [("dataforseo", "provider_error")]
    assert "duration_ms" in cov["providers_failed"][0]
    fetched = c.get(f"/v1/runs/{body['run']['run_id']}", headers=h).json()
    assert fetched["coverage"] == cov and fetched["error"]["code"] == "no_match_partial_coverage"
    listed_run = next(r for r in c.get("/v1/runs", headers=h).json()["items"] if r["run_id"] == body["run"]["run_id"])
    assert listed_run["coverage"] == cov
    ch = body["changes"]
    assert ch["status"] == "incomplete"
    assert ch["counts"] == {"records": known, "new": 0, "changed": 0, "removed": 0, "unchanged": known}
    assert ch["removed"] == []
    assert [(s["provider"], s["outcome"]) for s in ch["sources"]] == [("dataforseo", "provider_error"), ("apify", "no_match")]
    assert ch["error"].startswith("Incomplete: dataforseo did not answer, so this no_match covers only apify.")
    w = body["watch"]
    assert w["records"] == known and w["runs"] == 1
    assert w["last_changes"]["status"] == "incomplete" and w["last_changes"]["sources"] == ch["sources"]
    listed = c.get("/v1/watch", headers=h).json()["items"][0]["last_changes"]
    assert listed["status"] == "incomplete" and listed["sources"][0]["outcome"] == "provider_error"

    _set_input(wid, "diu open solicitations")
    body = c.post(f"/v1/watch/{wid}/refresh", headers=h).json()
    assert body["changes"]["status"] == "succeeded"
    assert body["changes"]["counts"] == {"records": known, "new": 0, "changed": 0, "removed": 0, "unchanged": known}


def test_no_match_from_every_provider_is_a_finding(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    created = c.post("/v1/watch", json={"name": "crm serp", "capability": "seo.serp", "input": {"keyword": "best crm"},
                                        "routing": {"max_cost": "0.05"}}, headers=h).json()
    wid, known = created["watch"]["watch_id"], created["watch"]["records"]
    _set_input(wid, "nomatch best crm")
    body = c.post(f"/v1/watch/{wid}/refresh", headers=h).json()
    ch = body["changes"]
    assert ch["status"] == "no_match" and ch["error"] is None
    assert body["run"]["error"]["code"] == "no_match"
    assert body["run"]["coverage"]["status"] == "complete" and body["run"]["coverage"]["providers_failed"] == []
    assert ch["counts"]["removed"] == known and ch["counts"]["records"] == 0
    assert {s["outcome"] for s in ch["sources"]} == {"no_match"}


def test_failover_to_a_provider_that_answered_is_a_complete_refresh(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    created = c.post("/v1/watch", json={"name": "crm serp", "capability": "seo.serp",
                                        "input": {"keyword": "fail:dataforseo best crm"},
                                        "routing": {"max_cost": "0.05"}}, headers=h).json()
    ch = created["changes"]
    assert ch["status"] == "succeeded" and ch["counts"]["new"] == created["watch"]["records"] > 0
    assert [(s["provider"], s["outcome"]) for s in ch["sources"]] == [("dataforseo", "provider_error"), ("apify", "succeeded")]
    cov = created["run"]["coverage"]
    assert cov["status"] == "complete" and [f["provider"] for f in cov["providers_failed"]] == ["dataforseo"]


def test_billed_no_match_after_a_failed_provider_is_still_a_finding(signed_up):
    from app.models import ProviderAttempt
    db = _db()
    run = ApiRun(organization_id=signed_up["org"], capability="aeo.mentions", status="no_match", charged_micro=12_000)
    db.add(run); db.flush()
    db.add_all([ProviderAttempt(run_id=run.id, provider="dataforseo", outcome="provider_error", detail="40101"),
                ProviderAttempt(run_id=run.id, provider="openai", outcome="no_match")])
    w = Watch(organization_id=signed_up["org"], capability="aeo.mentions", input={},
              fingerprints={"https://a": "x"}, pending_run_id=run.id)
    db.add(w); db.commit()
    assert watch_mod.reconcile(db, w)
    assert w.last_changes["status"] == "no_match" and w.last_changes["removed"] == ["https://a"] and w.fingerprints == {}
    assert watch_mod.coverage(run)["status"] == "complete"
    db.close()
