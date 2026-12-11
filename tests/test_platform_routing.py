from types import SimpleNamespace

import pytest


@pytest.fixture
def real_hn_validator(monkeypatch):
    from app import executor
    from app.adapters.hnsearch import HackerNewsAdapter
    original = executor.get_adapter
    monkeypatch.setattr(executor, 'get_adapter', lambda provider, capability:
                        HackerNewsAdapter() if provider == 'hnsearch' else original(provider, capability))


@pytest.mark.parametrize('platform', ['tiktok', 'instagram', 'x'])
def test_no_fallback_run_skips_the_provider_that_does_not_serve_the_platform(signed_up, real_hn_validator, platform):
    response = signed_up['client'].post('/v1/run', json={
        'capability': 'social.search',
        'input': {'platform': platform, 'query': 'skincare', 'limit': 5},
        'routing': {'provider': 'auto', 'strategy': 'best_value', 'max_cost': '0.15', 'allow_fallback': False},
    }, headers=signed_up['headers'])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'succeeded', result
    assert 'hnsearch' not in [attempt['provider'] for attempt in result['attempts']]


def test_covers_drops_only_a_coverage_gap(real_hn_validator):
    from app import executor
    covers = lambda payload: executor.input_covers(None, 'org', 'social.search', payload)
    assert covers({'platform': 'tiktok', 'query': 'crm'})('hnsearch') is False
    assert covers({'platform': 'hackernews', 'query': 'crm'})('hnsearch') is True
    assert covers({'platform': 'hackernews'})('hnsearch') is True


def test_covers_leaves_inputs_without_a_platform_alone():
    from app import executor
    assert executor.input_covers(None, 'org', 'web.scrape', {'url': 'https://example.com'}) is None




def _body(capability, payload, max_cost='0.15', endpoint=None, provider=None):
    return SimpleNamespace(capability=capability, input=payload, endpoint=endpoint, provider=provider,
                           routing=SimpleNamespace(max_cost=max_cost))


@pytest.mark.parametrize('capability,payload', [
    ('social.search', {'platform': 'tiktok', 'query': 'skincare', 'limit': 10}),
    ('social.profile', {'platform': 'instagram', 'handle': 'creator'}),
    ('social.posts', {'platform': 'tiktok', 'handle': 'creator', 'limit': 10}),
    ('social.post', {'platform': 'instagram', 'url': 'https://www.instagram.com/p/abc/'}),
    ('web.scrape', {'url': 'https://example.com'}),
])
def test_findugc_grant_allows_its_calls(capability, payload):
    from app.chorus_policy import validate_chorus_run
    assert validate_chorus_run(_body(capability, payload))


@pytest.mark.parametrize('body', [
    _body('email.send', {'to': 'a@example.com'}),
    _body('social.post', {'platform': 'reddit', 'url': 'https://reddit.com/r/a/b'}),
    _body('social.post', {'platform': 'tiktok', 'url': 'https://tiktok.com/@a/video/1'}, max_cost='0.16'),
    _body(None, {'postURLs': ['https://tiktok.com/@a/video/1']}, max_cost='1.50', endpoint='/clockworks/tiktok-scraper', provider='apify'),
    _body('social.search', {'platform': 'tiktok', 'query': 'x'}, provider='apify'),
])
def test_findugc_grant_refuses_everything_else(body):
    from app.chorus_policy import validate_chorus_run
    assert not validate_chorus_run(body)


