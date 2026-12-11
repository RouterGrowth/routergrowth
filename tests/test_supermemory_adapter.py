
import importlib

import httpx
import pytest

from app.adapters.base import RawProviderResponse
from app.catalog import CAPABILITIES, effective_status, provider_status

ORG = "org_ABC123xyz"


def _mod():
    return importlib.import_module("app.adapters.supermemory")


def _err():
    return importlib.import_module("app.errors").ApiError


def _adapter(org=ORG):
    a = _mod().SupermemoryAdapter(0)
    a.context = {"organization_id": org}
    return a


def _wire(monkeypatch, responses):
    calls = []
    queue = list(responses)

    def fake(method, url, **kw):
        request = httpx.Request(method, url, **kw)
        calls.append(request)
        status, body = queue.pop(0) if queue else (200, {})
        return httpx.Response(status, json=body, request=request)

    monkeypatch.setattr(_mod(), "send", fake)
    return calls




def test_validate_add_modes_and_limits():
    a, Err = _adapter(), _err()
    ok = a.validate_input("memory.add", {"content": "Acme runs on HubSpot.", "namespace": "Lead: Acme"})
    assert ok["namespace"] == "lead-acme" and ok["instant"] is False and ok["metadata"] == {}
    with pytest.raises(Err):
        a.validate_input("memory.add", {})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "facts": ["y"]})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "container_tag": "rg-other"})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "namespace": "!!!"})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "custom_id": "has space"})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "metadata": {"nested": {"a": 1}}})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x", "document_date": "yesterday"})
    assert a.validate_input("memory.add", {"content": "x", "document_date": "2026-09-08"})["document_date"] == "2026-09-08"
    with pytest.raises(Err):
        a.validate_input("memory.add", {"content": "x" * (_mod().MAX_CONTENT + 1)})
    conv = a.validate_input("memory.add", {"messages": [{"role": "user", "content": "hi", "extra": 1},
                                                         {"role": "assistant", "content": "hello"}]})
    assert conv["conversation_id"].startswith("conv-") and conv["messages"][0] == {"role": "user", "content": "hi"}
    assert conv["conversation_id"] == a.validate_input("memory.add", {"messages": [{"role": "user", "content": "hi"}]})["conversation_id"]
    with pytest.raises(Err):
        a.validate_input("memory.add", {"messages": [{"role": "bot", "content": "hi"}]})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"messages": [{"role": "user", "content": "hi"}], "conversation_id": "a b"})
    facts = a.validate_input("memory.add", {"facts": [" Acme uses HubSpot ", "", "Maria owns the budget"], "static": True})
    assert facts["facts"] == ["Acme uses HubSpot", "Maria owns the budget"] and facts["static"] is True
    with pytest.raises(Err):
        a.validate_input("memory.add", {"facts": ["x"] * 51})
    with pytest.raises(Err):
        a.validate_input("memory.add", {"facts": "not a list"})


def test_validate_recall_and_forget():
    a, Err = _adapter(), _err()
    s = a.validate_input("memory.search", {"query": " who runs Acme ", "limit": 500, "threshold": 1})
    assert s["query"] == "who runs Acme" and s["limit"] == 50 and s["threshold"] == 1.0 and s["mode"] == "memories"
    with pytest.raises(Err):
        a.validate_input("memory.search", {"query": "x", "mode": "graph"})
    with pytest.raises(Err):
        a.validate_input("memory.search", {"query": "x", "threshold": 2})
    with pytest.raises(Err):
        a.validate_input("memory.search", {"query": "x", "rerank": "yes"})
    with pytest.raises(Err):
        a.validate_input("memory.search", {})
    p = a.validate_input("memory.profile", {"namespace": "lead:acme", "sections": ["static"]})
    assert p["query"] == "" and "limit" not in p
    with pytest.raises(Err):
        a.validate_input("memory.profile", {"sections": ["everything"]})
    lst = a.validate_input("memory.list", {"limit": 1000, "page": 0})
    assert lst["limit"] == 100 and lst["page"] == 1 and lst["sort"] == "createdAt"
    with pytest.raises(Err):
        a.validate_input("memory.list", {"sort": "similarity"})
    f = a.validate_input("memory.forget", {"query": "everything about Titan", "dry_run": True, "max_forget": 9_999})
    assert f["max_forget"] == 500 and f["threshold"] == 0.5
    with pytest.raises(Err):
        a.validate_input("memory.forget", {})
    with pytest.raises(Err):
        a.validate_input("memory.forget", {"memory_id": "m1", "query": "x"})
    with pytest.raises(Err):
        a.validate_input("memory.forget", {"memory_id": "m1", "dry_run": True})
    with pytest.raises(Err) as e:
        _mod().SupermemoryAdapter(0).execute("memory.search", {"query": "x"}, None)
    assert e.value.code == "invalid_request"


def test_execute_scopes_every_call_to_the_workspace_tag(monkeypatch):
    a, m = _adapter(), _mod()
    tag = m.container_tag(ORG, "lead:acme")
    monkeypatch.setattr(m.get_settings(), "supermemory_api_key", "sm_test")
    calls = _wire(monkeypatch, [(200, {"id": "doc_1", "status": "queued"}),
                                (200, {"id": "doc_2", "conversationId": "c1", "status": "queued"}),
                                (201, {"documentId": None, "memories": [{"id": "mem_1", "memory": "Acme uses HubSpot", "isStatic": True}]}),
                                (200, {"results": []}), (200, {"profile": {"static": [], "dynamic": []}}),
                                (200, {"memoryEntries": [], "pagination": {}}),
                                (200, {"id": "mem_1", "forgotten": True}),
                                (200, {"dryRun": True, "count": 1, "summary": "1 match", "candidates": []})])
    a.execute("memory.add", a.validate_input("memory.add", {"content": "Acme runs on HubSpot", "namespace": "lead:acme",
                                                             "custom_id": "note-1", "instant": True, "metadata": {"source": "call"}}), None)
    a.execute("memory.add", a.validate_input("memory.add", {"messages": [{"role": "user", "content": "hi"}], "conversation_id": "c1",
                                                             "namespace": "lead:acme"}), None)
    a.execute("memory.add", a.validate_input("memory.add", {"facts": ["Acme uses HubSpot"], "static": True, "namespace": "lead:acme"}), None)
    a.execute("memory.search", a.validate_input("memory.search", {"query": "crm", "namespace": "lead:acme", "include_related": True}), None)
    a.execute("memory.profile", a.validate_input("memory.profile", {"namespace": "lead:acme", "query": "pricing", "sections": ["static"]}), None)
    a.execute("memory.list", a.validate_input("memory.list", {"namespace": "lead:acme"}), None)
    a.execute("memory.forget", a.validate_input("memory.forget", {"memory_id": "mem_1", "namespace": "lead:acme", "reason": "stale"}), None)
    a.execute("memory.forget", a.validate_input("memory.forget", {"query": "old pricing", "namespace": "lead:acme", "dry_run": True}), None)
    import json
    bodies = [json.loads(c.content) for c in calls]
    paths = [c.url.path for c in calls]
    assert paths == ["/v3/documents", "/v4/conversations", "/v4/memories", "/v4/search", "/v4/profile",
                     "/v4/memories/list", "/v4/memories", "/v4/memories/forget-matching"]
    assert [c.method for c in calls][6] == "DELETE"
    assert all(c.headers["authorization"] == "Bearer sm_test" for c in calls)
    assert bodies[0] == {"content": "Acme runs on HubSpot", "containerTag": tag, "customId": "note-1",
                         "metadata": {"source": "call"}, "dreaming": "instant"}
    assert bodies[1]["containerTags"] == [tag] and bodies[1]["conversationId"] == "c1"
    assert bodies[2] == {"memories": [{"content": "Acme uses HubSpot", "isStatic": True}], "containerTag": tag}
    assert bodies[3]["containerTag"] == tag and bodies[3]["q"] == "crm" and bodies[3]["include"] == {"relatedMemories": True}
    assert bodies[4] == {"containerTag": tag, "q": "pricing", "threshold": 0.6, "include": ["static"]}
    assert bodies[5]["containerTags"] == [tag]
    assert bodies[6] == {"id": "mem_1", "containerTag": tag, "reason": "stale"}
    assert bodies[7] == {"query": "old pricing", "containerTag": tag, "dryRun": True, "threshold": 0.5, "maxForget": 100}
    for b in bodies:
        tags = [b.get("containerTag")] + list(b.get("containerTags") or [])
        assert all(t is None or t == tag for t in tags)


def test_facts_fall_back_to_a_document_when_the_space_is_new(monkeypatch):
    a = _adapter()
    calls = _wire(monkeypatch, [(404, {"error": "Space not found for the given containerTag"}),
                                (200, {"id": "doc_9", "status": "queued"})])
    resp = a.execute("memory.add", a.validate_input("memory.add", {"facts": ["Acme uses HubSpot", "Maria owns the budget"]}), None)
    assert [c.url.path for c in calls] == ["/v4/memories", "/v3/documents"]
    import json
    assert json.loads(calls[1].content)["content"] == "Acme uses HubSpot\nMaria owns the budget"
    assert json.loads(calls[1].content)["dreaming"] == "instant"
    assert a.classify("memory.add", resp).kind == "succeeded"
    out = a.normalize("memory.add", resp)
    assert out["document_id"] == "doc_9" and "memories" not in out and "extracting" in out["next_step"]


def test_document_delete_checks_ownership_first(monkeypatch):
    a, m = _adapter(), _mod()
    tag = m.container_tag(ORG)
    calls = _wire(monkeypatch, [(200, {"id": "doc_x", "containerTags": ["rg-someoneelse"]})])
    resp = a.execute("memory.forget", a.validate_input("memory.forget", {"document_id": "doc_x"}), None)
    assert len(calls) == 1 and calls[0].method == "GET"
    out = a.classify("memory.forget", resp)
    assert out.kind == "no_match" and out.billable is False
    calls = _wire(monkeypatch, [(200, {"id": "doc_x", "containerTags": [tag]}), (200, {})])
    resp = a.execute("memory.forget", a.validate_input("memory.forget", {"document_id": "doc_x"}), None)
    assert [c.method for c in calls] == ["GET", "DELETE"] and calls[1].url.path == "/v3/documents/doc_x"
    assert a.classify("memory.forget", resp).kind == "succeeded"
    assert a.normalize("memory.forget", resp) == {"forgotten": 1, "document_id": "doc_x", "dry_run": False}


def test_classify_and_normalize():
    a = _adapter()
    R = RawProviderResponse
    assert a.classify("memory.search", R(408, {"error": "supermemory timed out"}, 1)).kind == "provider_timeout"
    assert a.classify("memory.search", R(429, {}, 1)).kind == "provider_rate_limited"
    assert a.classify("memory.search", R(402, {}, 1)).kind == "provider_error"
    assert a.classify("memory.search", R(401, {"error": "bad key"}, 1)).kind == "provider_error"
    assert a.classify("memory.search", R(500, {"error": "boom"}, 1)).kind == "provider_error"
    miss = a.classify("memory.search", R(200, {"results": [], "total": 0}, 1))
    assert miss.kind == "no_match" and miss.billable is False
    hit = R(200, {"results": [{"id": "m1", "memory": "Acme uses HubSpot", "similarity": 0.91234, "updatedAt": "2026-09-08",
                               "metadata": None, "documents": [{"id": "d1"}],
                               "context": {"parents": [{"relation": "updates", "memory": "Acme used Salesforce"}], "related": []}},
                              {"id": "c1", "chunk": "…HubSpot since 2024…", "similarity": 0.7, "updatedAt": "2026-09-08", "metadata": {}}],
                  "timing": 88, "total": 2}, 1)
    assert a.classify("memory.search", hit).kind == "succeeded"
    out = a.normalize("memory.search", hit)
    assert out["count"] == 2 and out["timing_ms"] == 88
    assert out["results"][0] == {"id": "m1", "text": "Acme uses HubSpot", "kind": "memory", "similarity": 0.912,
                                 "updated_at": "2026-09-08", "metadata": {}, "document_ids": ["d1"],
                                 "related": [{"relation": "updates", "text": "Acme used Salesforce"}]}
    assert out["results"][1]["kind"] == "chunk" and "related" not in out["results"][1]
    empty = a.classify("memory.profile", R(200, {"profile": {"static": [], "dynamic": [], "buckets": {"tools": []}}}, 1))
    assert empty.kind == "no_match"
    prof = R(200, {"profile": {"static": ["Runs on HubSpot"], "dynamic": ["Asked about pricing"], "buckets": {"tools": ["HubSpot"]}},
                   "searchResults": {"results": [{"id": "m2", "memory": "Budget owner is Maria", "similarity": 0.8, "updatedAt": "x", "metadata": None}],
                                     "total": 1, "timing": 50}}, 1)
    assert a.classify("memory.profile", prof).kind == "succeeded"
    out = a.normalize("memory.profile", prof)
    assert out["count"] == 3 and out["results"][0]["text"] == "Budget owner is Maria"
    assert out["context"] == "Known:\n- Runs on HubSpot\nRecent:\n- Asked about pricing\ntools:\n- HubSpot\nRelevant now:\n- Budget owner is Maria"
    lst = R(200, {"memoryEntries": [{"id": "m1", "memory": "x", "version": 2, "isLatest": True, "isForgotten": False, "isStatic": True,
                                     "isInference": None, "createdAt": "a", "updatedAt": "b", "metadata": None, "documentIds": ["d1"]}],
                  "pagination": {"currentPage": 1, "totalItems": 1, "totalPages": 1}}, 1)
    assert a.classify("memory.list", lst).kind == "succeeded"
    out = a.normalize("memory.list", lst)
    assert out["memories"][0]["static"] and out["memories"][0]["inferred"] is False and out["total"] == 1
    assert a.classify("memory.list", R(200, {"memoryEntries": []}, 1)).kind == "no_match"
    gone = a.classify("memory.forget", R(409, {"error": "already forgotten"}, 1))
    assert gone.kind == "no_match" and gone.billable is False
    assert a.classify("memory.forget", R(404, {"error": "Memory not found"}, 1)).billable is False
    dry = R(200, {"dryRun": True, "count": 2, "summary": "2 would go", "forgetBatchId": None, "_mode": "query",
                  "candidates": [{"id": "m1", "memory": "old price", "score": 0.77}, {"id": "m2", "memory": "older price", "score": 0.6}]}, 1)
    assert a.classify("memory.forget", dry).kind == "succeeded"
    out = a.normalize("memory.forget", dry)
    assert out["forgotten"] == 0 and out["matched"] == 2 and out["dry_run"] and len(out["memories"]) == 2
    real = R(200, {"dryRun": False, "count": 0, "summary": "nothing matched", "forgetBatchId": None, "_mode": "query"}, 1)
    assert a.classify("memory.forget", real).kind == "no_match"
    added = R(201, {"documentId": None, "memories": [{"id": "mem_1", "memory": "Acme uses HubSpot", "isStatic": True}], "_mode": "facts"}, 1)
    assert a.classify("memory.add", added).kind == "succeeded"
    out = a.normalize("memory.add", added)
    assert out["memories"] == [{"id": "mem_1", "text": "Acme uses HubSpot", "static": True}] and out["status"] == "done"
    conv = R(200, {"id": "doc_2", "conversationId": "c1", "status": "queued", "_mode": "conversation"}, 1)
    assert a.normalize("memory.add", conv)["conversation_id"] == "c1"






def test_sandbox_run_is_simulated(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", headers=h, json={"capability": "memory.add",
                                           "input": {"facts": ["Acme uses HubSpot"], "namespace": "lead:acme", "static": True}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["result"]["simulated"] is True and body["result"]["mode"] == "facts"
    assert body["result"]["memories"][0]["text"] == "Acme uses HubSpot"
    r = c.post("/v1/run", headers=h, json={"capability": "memory.profile", "input": {"namespace": "lead:acme"}})
    assert r.status_code == 200 and r.json()["result"]["context"].startswith("Known:")
    r = c.post("/v1/run", headers=h, json={"capability": "memory.forget", "input": {"query": "acme", "dry_run": True}})
    assert r.status_code == 200 and r.json()["result"]["forgotten"] == 0
    r = c.post("/v1/run", headers=h, json={"capability": "memory.search", "input": {"namespace": "lead:acme"}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
