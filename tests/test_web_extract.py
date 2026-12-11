
import pytest

from app import extract_templates, watch as watch_mod
from app.adapters.firecrawl import EXTRACT_CREDITS, FirecrawlAdapter, _body
from app.adapters.base import RawProviderResponse
from app.catalog import CAPABILITIES
from app.errors import ApiError
from app.models import ApiRun


def test_every_template_shares_the_records_spine():
    for name, t in extract_templates.TEMPLATES.items():
        props = t["schema"]["properties"]
        assert "records" in props and props["records"]["type"] == "array", name
        assert "page_date" in props, name
        assert "evidence_text" in props["records"]["items"]["properties"], name
        assert "records" in t["schema"]["required"], name
        assert t["prompt"], name
    assert set(CAPABILITIES["web.extract"]["input_schema"]["properties"]["template"]["enum"]) == set(extract_templates.TEMPLATES)


def test_body_uses_the_template_or_a_custom_schema():
    b = _body("web.extract", {"url": "https://www.navy.mil/Leadership/ ", "template": "leadership_page"})
    assert b["url"] == "https://www.navy.mil/Leadership/" and b["onlyMainContent"] is True
    fmt = [f for f in b["formats"] if isinstance(f, dict)][0]
    assert fmt["type"] == "json" and fmt["schema"] is extract_templates.TEMPLATES["leadership_page"]["schema"]
    assert "Do not invent" in fmt["prompt"] and "markdown" in b["formats"]

    custom = {"type": "object", "properties": {"records": {"type": "array", "items": {"type": "object"}}}, "required": ["records"]}
    b = _body("web.extract", {"url": "https://x.example/", "schema": custom, "prompt": "list the boards"})
    fmt = [f for f in b["formats"] if isinstance(f, dict)][0]
    assert fmt["schema"] is custom and fmt["prompt"] == "list the boards"


def test_validate_refuses_missing_template_and_bad_schema():
    a = FirecrawlAdapter(price_micro=0)
    with pytest.raises(ApiError):
        a.validate_input("web.extract", {"url": "https://x.example/"})
    with pytest.raises(ApiError):
        a.validate_input("web.extract", {"url": "https://x.example/", "template": "menu"})
    with pytest.raises(ApiError):
        a.validate_input("web.extract", {"url": "https://x.example/", "schema": {"type": "array"}})
    with pytest.raises(ApiError):
        a.validate_input("web.extract", {"url": "navy.mil", "template": "official_bio"})
    assert a.validate_input("web.extract", {"url": "https://x.example/", "template": "official_bio"})


def _resp(json_block, markdown="# Leadership", credits=None, status=200):
    body = {"success": True, "_template": "leadership_page",
            "data": {"markdown": markdown, "json": json_block,
                     "metadata": {"title": "\n\tNavy Leadership\n", "sourceURL": "https://www.navy.mil/Leadership/", "statusCode": 200}}}
    if credits is not None:
        body["creditsUsed"] = credits
    return RawProviderResponse(status, body, 900)




def test_extracted_records_key_on_the_person_for_watches():
    run = ApiRun(organization_id="org_x", capability="web.extract", status="succeeded")
    run.result = {"url": "https://www.navy.mil/Leadership/", "records": [
        {"name": "Jane Doe", "title": "Program Manager", "source_url": "https://www.navy.mil/Leadership/", "evidence_text": "x"},
        {"name": "John Roe", "title": "Deputy", "source_url": "https://www.navy.mil/Leadership/", "evidence_text": "y"}]}
    recs = watch_mod.records(run)
    assert [watch_mod.record_key(r) for r in recs] == [("name", "jane doe"), ("name", "john roe")]
    a = watch_mod.fingerprint({"name": "Jane Doe", "title": "Program Manager", "source_url": "u"})
    b = watch_mod.fingerprint({"name": "Jane Doe", "title": "Deputy Program Manager", "source_url": "u"})
    assert a != b


def test_sandbox_run_and_watch_end_to_end(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", json={"capability": "web.extract", "input": {"url": "https://www.navy.mil/Leadership/", "template": "leadership_page"},
                                "routing": {"max_cost": "0.05"}}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded" and len(body["result"]["records"]) == 3
    assert body["result"]["records"][0]["source_url"] == "https://www.navy.mil/Leadership/"
    w = c.post("/v1/watch", json={"name": "Navy leadership", "capability": "web.extract",
                                  "input": {"url": "https://www.navy.mil/Leadership/", "template": "leadership_page"},
                                  "routing": {"max_cost": "0.05"}}, headers=h).json()
    assert w["watch"]["key_field"] == "name" and w["changes"]["counts"]["new"] == 3


