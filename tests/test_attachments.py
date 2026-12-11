
import base64
import importlib

import httpx
import pytest


PDF = base64.b64encode(b"%PDF-1.4 fake deck " * 40).decode()
INBOX = "rg-abc123xy-main@agentmail.to"


def _att():
    return importlib.import_module("app.attachments")


def _caps():
    return importlib.import_module("app.catalog").CAPABILITIES


def _api_error():
    return importlib.import_module("app.errors").ApiError


def _adapter(org="org_ABC123xyz"):
    a = importlib.import_module("app.adapters.agentmail").AgentMailAdapter(0)
    a.context = {"organization_id": org}
    return a


def _send(**extra):
    return {"inbox_id": INBOX, "to": "a@b.co", "subject": "deck", "text": "attached", **extra}



def test_validate_normalizes_inline_and_url_items():
    out = _att().validate([{"filename": "deck.pdf", "data_base64": PDF},
                                {"filename": "notes.txt", "content_type": "Text/Plain",
                                 "url": "https://files.example.com/notes.txt?sig=abc", "size_bytes": 12}])
    assert out[0] == {"filename": "deck.pdf", "content_type": "application/pdf",
                      "data_base64": PDF, "size_bytes": len(base64.b64decode(PDF))}
    assert out[1] == {"filename": "notes.txt", "content_type": "text/plain",
                      "url": "https://files.example.com/notes.txt?sig=abc", "size_bytes": 12}
    assert _att().validate(None) == [] and _att().validate([]) == []
    assert _att().validate([{"filename": "a.bin", "data_base64": PDF[:40] + "\n" + PDF[40:]}])[0]["data_base64"] == PDF
    assert _att().validate([{"filename": "deck", "data_base64": PDF}])[0]["content_type"] == "application/octet-stream"


@pytest.mark.parametrize("bad", [
    "not a list", [1], [{"filename": "deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://x.example/a", "data_base64": PDF}],
    [{"data_base64": PDF}], [{"filename": "../deck.pdf", "data_base64": PDF}],
    [{"filename": "a\\b.pdf", "data_base64": PDF}], [{"filename": "x" * 256, "data_base64": PDF}],
    [{"filename": "deck.pdf", "content_type": "pdf", "data_base64": PDF}],
    [{"filename": "deck.pdf", "data_base64": "not*base64"}], [{"filename": "deck.pdf", "data_base64": "abc"}],
    [{"filename": "deck.pdf", "data_base64": 12}],
    [{"filename": "deck.pdf", "url": "http://files.example.com/deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://user:pw@files.example.com/deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://localhost/deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://10.0.0.8/deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://files.internal/deck.pdf"}],
    [{"filename": "deck.pdf", "url": "https://files.example.com/deck.pdf", "size_bytes": -1}],
    [{"filename": "deck.pdf", "url": "https://files.example.com/deck.pdf", "size_bytes": "big"}],
    [{"filename": f"{i}.pdf", "data_base64": PDF} for i in range(11)],
])
def test_validate_rejects_what_a_provider_would(bad):
    with pytest.raises(_api_error()) as e:
        _att().validate(bad)
    assert e.value.code == "invalid_request" and "attachments" in e.value.message


def test_size_caps_inline_and_total(monkeypatch):
    assert _att().decoded_size(PDF) == len(base64.b64decode(PDF))
    assert _att().decoded_size("") == 0 and _att().decoded_size("QQ==") == 1
    monkeypatch.setattr(_att(), "MAX_INLINE_BYTES", 1000)
    monkeypatch.setattr(_att(), "MAX_TOTAL_BYTES", 5000)
    with pytest.raises(_api_error()) as e:
        _att().validate([{"filename": "deck.pdf", "data_base64": base64.b64encode(b"x" * 1001).decode()}])
    assert "url instead" in e.value.message
    with pytest.raises(_api_error()) as e:
        _att().validate([{"filename": f"{i}.bin", "data_base64": base64.b64encode(b"x" * 400).decode()} for i in range(3)])
    assert "Inline attachments total" in e.value.message
    with pytest.raises(_api_error()) as e:
        _att().validate([{"filename": "a.pdf", "url": "https://f.example.com/a", "size_bytes": 4000},
                              {"filename": "b.pdf", "url": "https://f.example.com/b", "size_bytes": 1001}])
    assert "10 MB" not in e.value.message and "cap is 0 MB" in e.value.message
    ok = _att().validate([{"filename": "a.pdf", "url": "https://f.example.com/a", "size_bytes": 4000},
                               {"filename": "b.bin", "data_base64": base64.b64encode(b"x" * 999).decode()}])
    assert [i["size_bytes"] for i in ok] == [4000, 999]


def test_redact_drops_inline_bytes_and_keeps_the_rest():
    sent = _send(attachments=[{"filename": "deck.pdf", "content_type": "application/pdf", "data_base64": PDF},
                              {"filename": "notes.txt", "url": "https://f.example.com/notes.txt"}])
    out = _att().redact(sent)
    assert out["to"] == "a@b.co" and "data_base64" not in str(out)
    assert out["attachments"][0] == {"filename": "deck.pdf", "content_type": "application/pdf",
                                     "size_bytes": len(base64.b64decode(PDF)), "inline": True, "stored": False}
    assert out["attachments"][1] == {"filename": "notes.txt", "url": "https://f.example.com/notes.txt"}
    assert sent["attachments"][0]["data_base64"] == PDF
    assert _att().redact(_send()) is None and _att().redact(out) is None
    assert _att().redact({"attachments": "junk"}) is None



def test_catalog_documents_attachments_on_email_send():
    schema = _caps()["email.send"]["input_schema"]["properties"]["attachments"]
    assert schema["type"] == "array" and schema["maxItems"] == _att().MAX_FILES
    assert set(schema["items"]["properties"]) == {"filename", "content_type", "url", "data_base64", "size_bytes"}
    assert "attachments" in _caps()["email.send"]["output_fields"]
    assert _caps()["email.send"]["example_input"]["attachments"][0]["url"].startswith("https://")
    assert "attachments" not in _caps()["gmail.send"]["input_schema"]["properties"]




def test_agentmail_receives_content_or_url_on_send_and_reply(monkeypatch):
    am = importlib.import_module("app.adapters.agentmail")
    posts = []

    def fake_post(url, json=None, headers=None, timeout=None):
        posts.append((url, json))
        return httpx.Response(200, json={"message_id": "msg_9", "thread_id": "thr_9",
                                         "attachments": [{"filename": "deck.pdf", "content_type": "application/pdf", "size": 760}]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(am.httpx, "post", fake_post)
    monkeypatch.setattr(am, "get_settings", lambda: type("S", (), {"agentmail_api_key": "k"})())
    a = _adapter()
    p = a.validate_input("email.send", _send(attachments=[
        {"filename": "deck.pdf", "data_base64": PDF},
        {"filename": "notes.txt", "content_type": "text/plain", "url": "https://f.example.com/notes.txt"}]))
    r = a.execute("email.send", p, None)
    url, body = posts[-1]
    assert url.endswith(f"/inboxes/{INBOX}/messages/send") and body["subject"] == "deck"
    assert body["attachments"] == [
        {"filename": "deck.pdf", "content_type": "application/pdf", "content_disposition": "attachment", "content": PDF},
        {"filename": "notes.txt", "content_type": "text/plain", "content_disposition": "attachment",
         "url": "https://f.example.com/notes.txt"}]
    assert a.classify("email.send", r).billable
    out = a.normalize("email.send", r)
    assert out["message_id"] == "msg_9" and out["attachments"] == [{"filename": "deck.pdf", "content_type": "application/pdf", "size_bytes": 760}]

    p = a.validate_input("email.send", {"inbox_id": INBOX, "to": "a@b.co", "text": "re", "in_reply_to": "msg_1",
                                        "attachments": [{"filename": "deck.pdf", "data_base64": PDF}]})
    a.execute("email.send", p, None)
    url, body = posts[-1]
    assert url.endswith(f"/inboxes/{INBOX}/messages/msg_1/reply") and body["attachments"][0]["content"] == PDF and "subject" not in body

    a.execute("email.send", a.validate_input("email.send", _send()), None)
    assert "attachments" not in posts[-1][1]



def test_run_input_is_stored_without_the_inline_bytes(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", headers=h, json={"capability": "email.send", "input": _send(
        to=["Alex.Rivera@acme-corp.io"], attachments=[{"filename": "deck.pdf", "content_type": "application/pdf", "data_base64": PDF},
                                                      {"filename": "notes.txt", "url": "https://f.example.com/notes.txt"}])})
    assert r.status_code == 200 and r.json()["status"] == "succeeded", r.text
    d = c.get("/v1/history", headers=h, params={"q": "alex.rivera@acme-corp.io"}).json()
    item = next(i for i in d["items"] if i["capability"] == "email.send")
    assert "data_base64" not in str(item["input"])
    assert item["input"]["attachments"][0] == {"filename": "deck.pdf", "content_type": "application/pdf",
                                               "size_bytes": len(base64.b64decode(PDF)), "inline": True, "stored": False}
    assert item["input"]["attachments"][1]["url"] == "https://f.example.com/notes.txt"
    assert d["last_touch"]["channel"] == "email"


def test_malformed_attachments_fail_the_run_before_any_hold(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", headers=h, json={"capability": "email.send",
                                           "input": _send(attachments=[{"filename": "deck.pdf", "url": "http://insecure.example/deck.pdf"}])})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_request" and "attachments[0].url" in r.json()["error"]["message"]
