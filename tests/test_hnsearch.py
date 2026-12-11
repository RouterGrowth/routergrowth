import pytest
from app.adapters.hnsearch import HackerNewsAdapter
from app.adapters.base import RawProviderResponse


@pytest.mark.parametrize('platform', ['x', 'reddit', 'facebook'])
def test_other_platforms_allow_provider_fallback(platform):
    with pytest.raises(Exception) as caught:
        HackerNewsAdapter().validate_input('social.search', {'platform': platform, 'query': 'CRM'})
    assert getattr(caught.value, 'code', None) == 'provider_not_available'


def test_hn_input_and_empty_results():
    a=HackerNewsAdapter()
    assert a.validate_input('social.search',{'platform':'hackernews','query':'CRM','limit':15})['limit']==15
    for p in [{'platform':'x','query':'CRM'},{'platform':'hackernews','query':'CRM','limit':-1},{'platform':'hackernews','query':''}]:
        with pytest.raises(Exception):a.validate_input('social.search',p)
    assert a.classify('social.search',RawProviderResponse(200,{'posts':[]},0)).billable is False
    assert a.classify('social.search',RawProviderResponse(502,{},0)).kind=='provider_error'


def test_hn_normalization(monkeypatch):
    import app.adapters.hnsearch as hn
    class R:
        status_code=200
        def json(self):return {'hits':[{'objectID':'123','comment_text':'Need <b>CRM</b> &amp; help','author':'buyer','created_at':'2026-09-19T00:00:00Z','story_title':'Ask HN: CRM','story_id':'99'}]}
    monkeypatch.setattr(hn.httpx,'get',lambda *a,**k:R())
    a=HackerNewsAdapter();r=a.execute('social.search',{'query':'CRM','limit':5},None)
    post=a.normalize('social.search',r)['posts'][0]
    assert post['url']=='https://news.ycombinator.com/item?id=123'
    assert '<b>' not in post['text'] and '& help' in post['text']
    assert post['parent_url']=='https://news.ycombinator.com/item?id=99'
