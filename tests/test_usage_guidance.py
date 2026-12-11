from types import SimpleNamespace

from app import executor
from app.adapters.apify import ApifyAdapter
from app.errors import err
from app.routing import RouteChoice
from app.usage_guidance import run_hints
import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")


def test_inspect_explains_people_route_requirements(signed_up):
    s = signed_up
    response = s['client'].post('/v1/inspect', json={'capability': 'people.search'}, headers=s['headers'])
    hints = ' '.join(response.json()['hints'])
    assert 'company_domains' in hints and 'person_ids' in hints
    assert 'when available' in hints and 'contact.verify' in hints
    assert 'Pinning' in hints and 'criteria' in hints


def test_pinned_receipt_explains_that_fallback_true_does_not_override_pin(signed_up):
    s = signed_up
    body = s['client'].post('/v1/run', headers=s['headers'], json={
        'capability': 'seo.serp', 'input': {'keyword': 'fail:apify test'},
        'routing': {'provider': 'apify', 'allow_fallback': True},
    }).json()
    assert len(body['attempts']) == 1
    assert 'pinned' in ' '.join(body['hints'])
    assert 'routing.provider="auto"' in ' '.join(body['hints'])
    assert body['billing']['charged'] == '0'






def test_unsupported_fallback_is_not_suggested(monkeypatch):
    monkeypatch.setattr(executor, 'rank', lambda *a, **k: [RouteChoice('unsupported', 999999, 'test', True)])
    class Unsupported:
        def validate_input(self, *args):
            raise err('provider_not_available', 'unsupported')
    monkeypatch.setattr(executor, 'get_adapter', lambda *a: Unsupported())
    assert executor.excluded_fallbacks_note('people.search', 'best_value', {}, 30000, [], payload={}) == ''


def test_raw_endpoint_and_blocked_run_do_not_suggest_routing_retries():
    for endpoint, status in [('/some/raw/endpoint', 'failed'), (None, 'blocked'), (None, 'cancelled')]:
        assert run_hints(SimpleNamespace(endpoint=endpoint, status=status)) == []


def test_people_miss_preserves_targeting():
    hints = run_hints(SimpleNamespace(endpoint=None, status='no_match', routing_opts={},
                                     capability='people.search', input={'company_domains': ['example.com']}))
    assert 'Preserve the original targeting criteria' in ' '.join(hints)
    assert 'routing.prefer apollo runs Apollo first' not in ' '.join(hints)


def test_discover_surfaces_people_guidance():
    from app.discover import hints
    result = hints('people search', [{'kind': 'capability', 'capability': 'people.search'}])
    assert any('routing.prefer apollo runs Apollo first' in h for h in result)
