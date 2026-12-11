
from app.adapters.endpoint import EndpointAdapter
from app.endpoints import actor_schema_to_spec, example_input, field_lines
from app.models import ProviderEndpoint

ACTOR = {"type": "object", "required": ["tweetIds"],
         "properties": {"tweetIds": {"type": "array", "title": "Tweet IDs", "prefill": ["2010751592346030461"],
                                     "description": "Add up to 10 X/Twitter tweet IDs."},
                        "format": {"type": "string", "enum": ["markdown", "json"], "default": "markdown"},
                        "limit": {"type": "integer"}}}


def _row(**kw):
    base = dict(provider="apify", endpoint="/parsebird/x-twitter-article-markdown", method="POST", title="X article markdown",
                input=actor_schema_to_spec(ACTOR), example=None, cost={"model": "per_event", "per_result_micro": 0})
    base.update(kw)
    return ProviderEndpoint(**base)


def test_example_comes_from_prefill_then_default_then_type():
    assert example_input(_row()) == {"tweetIds": ["2010751592346030461"]}
    spec = actor_schema_to_spec({"type": "object", "required": ["query", "format", "limit", "deep"],
                                 "properties": {"query": {"type": "string"}, "format": {"type": "string", "enum": ["md", "json"]},
                                                "limit": {"type": "integer", "default": 20}, "deep": {"type": "boolean"}}})
    assert example_input(_row(input=spec)) == {"query": "...", "format": "md", "limit": 20, "deep": False}
    assert example_input(_row(example={"tweetIds": ["1"]})) == {"tweetIds": ["1"]}
    assert example_input(_row(input=None)) == {}


def test_field_lines_carry_type_requirement_and_description():
    assert field_lines(_row(), ["tweetIds"]) == ["tweetIds (array, required): Add up to 10 X/Twitter tweet IDs."]
    assert field_lines(_row())[1:] == ["format (string)", "limit (integer)"]


def test_missing_field_error_explains_the_field_and_shows_an_example():
    adapter = EndpointAdapter(_row(), 1_000_000)
    try:
        adapter.validate_input({"body": {"urls": ["https://x.com/x/status/1"]}})
    except Exception as e:
        assert e.code == "invalid_request"
        assert "tweetIds (array, required): Add up to 10 X/Twitter tweet IDs." in e.message
        assert 'Example input: {"tweetIds": ["2010751592346030461"]}' in e.message
        assert e.details["example"] == {"tweetIds": ["2010751592346030461"]}
    else:
        raise AssertionError("missing field accepted")
