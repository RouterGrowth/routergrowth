import httpx
import pytest

from app.adapters.apify import ApifyAdapter, _people_search_input
from app.adapters import apify_people as people


def company(name='Compass Systems Inc.', domain='compass-sys-inc.com', ident='123', slug='compass-systems'):
    return {'id': ident, 'name': name, 'website': 'https://' + domain,
            'linkedinUrl': 'https://www.linkedin.com/company/' + slug}


def role(ident='123', name='Compass Systems Inc.', title='Engineer'):
    return {'companyId': ident, 'companyLinkedinUrl': 'https://www.linkedin.com/company/' + ident,
            'companyName': name, 'title': title}


def person(roles, name='Ada'):
    return {'firstName': name, 'lastName': 'Example', 'linkedinUrl': 'https://www.linkedin.com/in/' + name,
            'currentPosition': roles}


def mock_calls(monkeypatch, replies):
    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        reply = replies[len(calls)-1]
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply)
    monkeypatch.setattr(people.httpx, 'post', post)
    return calls






def test_domain_only_hit_uses_verified_company_url(monkeypatch):
    calls = mock_calls(monkeypatch, [[company()], [person([role()])]])
    response = ApifyAdapter(0).execute('people.search', {'company_domains':['compass-sys-inc.com']}, None)
    assert calls[1][1]['json']['currentCompanies'] == [company()['linkedinUrl']]
    assert len(response.payload['items']) == 1


def test_ambiguous_name_resolution_stops_without_charging_customer(monkeypatch):
    calls = mock_calls(monkeypatch, [[company(), company(ident='456', domain='elsewhere.com', slug='other-compass')]])
    a = ApifyAdapter(0)
    response = a.execute('people.search', {'companies':['Compass Systems Inc.']}, None)
    assert len(calls) == 1
    assert not a.classify('people.search', response).billable


def test_confidencial_domain_overrules_similar_name():
    rows = [company('Confidencial', 'unrelated.mx', '1', 'confidential'),
            company('Confidencial Inc', 'confidencial.io', '2', 'confidencial-inc')]
    target = {'name':'CONFIDENCIAL INC', 'domain':'confidencial.io'}
    assert people.resolve(target, rows)['id'] == '2'
    assert people.resolve(target, rows[:1]) is None


def test_concepts_beyond_does_not_resolve_other_word_order():
    assert people.resolve({'name':'Concepts Beyond LLC', 'domain':''},
                          [company('Beyond Concepts Advertising LLC')]) is None


def test_exact_company_ids_required_not_fuzzy_names():
    employer = people._identity(company())
    raw = [person([role('999', 'Compass Systems Inc.')]), person([{'companyName':'Compass Systems Inc.'}], 'MissingID')]
    assert people.filter_people(raw, [employer]) == []


def test_company_id_conflict_cannot_be_overridden_by_matching_url():
    r = role('999');r['companyLinkedinUrl'] = company()['linkedinUrl']
    assert not people.matches_role(r, people._identity(company()))




def test_dedup_and_ended_position():
    r = person([role()]); ended=person([{**role(),'endDate':{'year':2024}}], 'Former')
    assert len(people.filter_people([r, r, ended], [people._identity(company())])) == 1


def test_title_comes_from_matching_current_experience_only():
    r=person([{k:v for k,v in role().items() if k!='title'}])
    r['experience']=[{**role('999'), 'position':'Wrong role','endDate':None},
                     {**role(), 'title':'Former title','endDate':{'year':2020}},
                     {**role(), 'title':'Target CTO','endDate':None}]
    assert people.current_roles(r)[0]['title'] == 'Target CTO'


def test_no_company_search_remains_supported(monkeypatch):
    calls=mock_calls(monkeypatch, [[person([role()])]])
    r=ApifyAdapter(0).execute('people.search', {'titles':['Engineer'], 'limit':1}, None)
    assert len(calls)==1 and 'currentCompanies' not in calls[0][1]['json']
    assert len(r.payload['items'])==1




@pytest.mark.parametrize('bad',['htpps','localhost','https://example.com@evil',''])
def test_invalid_domains_fail_before_provider_call(bad):
    with pytest.raises(Exception):
        people.targets({'company_domains':[bad]})


def test_mismatched_filters_are_not_silently_ignored():
    with pytest.raises(Exception):
        people.targets({'companies':['A','B'], 'company_domains':['a.com']})


def test_builder_rejects_unresolved_company_names():
    with pytest.raises(Exception):
        _people_search_input({'companies':['Compass Systems']})
    assert people.company_url('https://linkedin.com.evil/company/test') == ''




@pytest.mark.parametrize('end',[None, {'text':'Present'}, 'Present', {'text':'Current'}])
def test_live_provider_present_end_date_is_not_former_employment(end):
    raw=person([{**role(), 'endDate':end}])
    assert len(people.filter_people([raw], [people._identity(company())]))==1


def test_resolver_searches_domain_as_well_as_name(monkeypatch):
    calls=mock_calls(monkeypatch, [[company()], [person([role()])]])
    ApifyAdapter(0).execute('people.search', {'companies':['Compass Systems'], 'company_domains':['compass-sys-inc.com']},None)
    assert calls[0][1]['json']['searches']==['compass-sys-inc.com','Compass Systems']


def test_full_response_recovers_concurrent_role_hidden_from_current_position():
    raw=person([{**role('999','Board elsewhere','Board Member'), 'endDate':{'text':'Present'}}])
    raw['experience']=[{**role(), 'endDate':{'text':'Present'}},
                       {**role('456','Past employer'), 'endDate':{'year':2020}}]
    kept=people.filter_people([raw],[people._identity(company())])
    assert len(kept)==1
    assert kept[0]['_matched_position']['companyId']=='123'
    assert len(kept[0]['currentPosition'])==2
    assert ApifyAdapter(0).normalize('people.search', people.RawProviderResponse(200, {'items':kept},0))['people'][0]['current_title']=='Engineer'


def test_experience_without_current_evidence_is_not_accepted():
    raw=person([]);raw['experience']=[role()]
    assert people.filter_people([raw],[people._identity(company())])==[]


def test_company_urls_accept_real_punctuation_without_accepting_paths():
    assert people.company_url('https://www.linkedin.com/company/combustion-research-and-flow-technology-inc./').endswith('inc.')
    assert people.company_url('https://www.linkedin.com/company/cse-%26-engineering/') == 'https://www.linkedin.com/company/cse-&-engineering'
    assert not people.company_url('https://www.linkedin.com/company/..')
    assert not people.company_url('https://www.linkedin.com/company/a%2Fb')




