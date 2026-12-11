

def test_list_omits_result_and_get_includes_it(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", json={"capability": "contact.find",
                                "input": {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"}},
               headers={**h, "Idempotency-Key": "list-payload-1"})
    assert r.status_code in (200, 202), r.text
    run_id = r.json()["run_id"]
    one = c.get(f"/v1/runs/{run_id}?wait=30", headers=h).json()
    assert one["done"] and "result" in one
    rows = c.get("/v1/runs", headers=h).json()["items"]
    mine = next(x for x in rows if x["run_id"] == run_id)
    assert "result" not in mine
    assert mine["poll_url"] == f"/v1/runs/{run_id}"
