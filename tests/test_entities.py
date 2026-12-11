
import importlib

from app import entities


def test_only_closed_entities_are_decoded():
    assert entities.decode("Rothschild &amp; Co") == "Rothschild & Co"
    assert entities.decode("I&#39;m &lt;3 &#x41;T&amp;T") == "I'm <3 AT&T"
    assert entities.decode("R&D at AT&T, Q&A; done") == "R&D at AT&T, Q&A; done"
    url = "https://example.com/?lang=en&region=au&copy=1&notify=yes&section=2&parameter=3"
    assert entities.decode(url) == url
    assert entities.decode("https://example.com/?a=1&amp;b=2") == "https://example.com/?a=1&b=2"
    assert entities.decode("&notanentity; &amp") == "&notanentity; &amp"


def test_decode_unwraps_double_encoded_entities():
    assert entities.decode("VP R&amp;amp;D") == "VP R&D"
    assert entities.decode("Tirard &amp;amp; Burgaud") == "Tirard & Burgaud"
    assert entities.decode("Directeur Recherche et D&amp;eacute;veloppement") == "Directeur Recherche et Développement"
    assert entities.decode("R&amp;amp;amp;amp;amp;amp;D").startswith("R&")


def test_clean_walks_the_payload_and_keeps_markup_fields():
    payload = {"companies": ["Rothschild &amp; Co", "Lazard"], "titles": ["Debt &amp; Capital Advisory"], "limit": 25,
               "filters": {"keywords": "M&amp;A"}, "html": "<p>Fish &amp; chips</p>", "content": "a &lt;div&gt; tag",
               "exclude": None}
    out = entities.clean(payload)
    assert out["companies"] == ["Rothschild & Co", "Lazard"] and out["titles"] == ["Debt & Capital Advisory"]
    assert out["filters"] == {"keywords": "M&A"} and out["limit"] == 25 and out["exclude"] is None
    assert out["html"] == "<p>Fish &amp; chips</p>" and out["content"] == "a &lt;div&gt; tag"
    assert payload["companies"][0] == "Rothschild &amp; Co"


def test_a_run_stores_and_sends_the_decoded_input(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    c.post("/v1/run", headers=h, json={"capability": "people.search", "input": {
        "companies": ["Rothschild &amp; Co"], "titles": ["Debt &amp; Capital Advisory"], "limit": 5}})
    db = importlib.import_module("app.db").SessionLocal()
    ApiRun = importlib.import_module("app.models").ApiRun
    try:
        run = db.query(ApiRun).filter(ApiRun.capability == "people.search").order_by(ApiRun.created_at.desc()).first()
        assert run is not None and run.input["companies"] == ["Rothschild & Co"]
        assert run.input["titles"] == ["Debt & Capital Advisory"]
    finally:
        db.close()
