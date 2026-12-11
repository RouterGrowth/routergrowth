from urllib.parse import parse_qs,urlsplit
from conftest import pkce_pair


def grant(client,scope='goss'):
    redirect='https://goss.example/auth/callback'
    verifier,challenge=pkce_pair()
    cid=client.post('/oauth/register',json={'redirect_uris':[redirect],'client_name':'Goss','scope':scope}).json()['client_id']
    issuer=client.get('/.well-known/oauth-authorization-server').json()['issuer']
    params={'client_id':cid,'redirect_uri':redirect,'scope':scope,'resource':issuer+'/v1','code_challenge':challenge,'state':'state'}
    page=client.get('/oauth/authorize',params={**params,'response_type':'code','code_challenge_method':'S256'})
    assert page.status_code==200
    assert ('Each data request is capped at $0.025' if scope=='goss' else 'Each data request is capped at $0.08') in page.text
    code=client.post('/v1/auth/request-code',json={'email':'goss@example.com'}).json()['dev_code']
    session=client.post('/v1/auth/verify-code',json={'email':'goss@example.com','code':code,'organization_name':'Goss tests'}).json()['session_token']
    h={'Authorization':'Bearer '+session}
    assert client.post('/oauth/consent',headers=h,json={**params,'scope':'mcp'}).status_code==400
    approved=client.post('/oauth/consent',headers=h,json=params)
    assert approved.status_code==200,approved.text
    code=parse_qs(urlsplit(approved.json()['redirect_to']).query)['code'][0]
    tokens=client.post('/oauth/token',data={'grant_type':'authorization_code','client_id':cid,'redirect_uri':redirect,'code':code,'code_verifier':verifier}).json()
    return cid,tokens


def test_goss_scope_identity_and_forbidden_operations(client):
    cid,t=grant(client)
    h={'Authorization':'Bearer '+t['access_token']}
    who=client.get('/v1/auth/whoami',headers=h).json()
    assert who['user']['id'] and who['oauth']['scope']=='goss'
    assert client.get('/v1/wallet',headers=h).status_code==200
    for method,path in [('GET','/v1/api-keys'),('GET','/v1/connected-apps'),('GET','/v1/runs'),('POST','/v1/inspect')]:
        assert client.request(method,path,headers=h,json={}).status_code==403
    for body in [
        {'capability':'contact.find','input':{}},
        {'capability':'social.search','input':{'platform':'reddit'},'routing':{'max_cost':'0.01'}},
        {'capability':'web.scrape','input':{},'routing':{'max_cost':'1'}},
        {'capability':'web.scrape','input':{},'routing':{'max_cost':'NaN'}},
        {'provider':'dataforseo','endpoint':'/raw','routing':{'max_cost':'0.01'}},
    ]:
        assert client.post('/v1/run',headers=h,json=body).status_code==403
    r=client.post('/v1/run',headers=h,json={'capability':'social.search','input':{'platform':'x','query':'test'},'routing':{'max_cost':'0.025'},'async':True})
    assert r.status_code==202,r.text
    assert client.get('/v1/runs/'+r.json()['run_id'],headers=h).status_code==200


def test_goss_revocation_invalidates_refreshed_family(client):
    cid,t=grant(client)
    newer=client.post('/oauth/token',data={'grant_type':'refresh_token','client_id':cid,'refresh_token':t['refresh_token']}).json()
    client.post('/oauth/revoke',data={'token':t['refresh_token']})
    assert client.get('/v1/wallet',headers={'Authorization':'Bearer '+newer['access_token']}).status_code==401
    assert client.post('/oauth/token',data={'grant_type':'refresh_token','client_id':cid,'refresh_token':newer['refresh_token']}).status_code==400


def test_multi_source_grant_retains_operation_and_price_limits(client):
    cid,t=grant(client,'goss_social')
    h={'Authorization':'Bearer '+t['access_token']}
    for platform in ['x','reddit','facebook','hackernews']:
        r=client.post('/v1/run',headers=h,json={'capability':'social.search','input':{'platform':platform,'query':'crm','limit':1},'routing':{'max_cost':'0.08'},'async':True})
        assert r.status_code==202,r.text
    for platform,cap in [('linkedin','0.08'),('bluesky','0.08'),('reddit','0.081')]:
        r=client.post('/v1/run',headers=h,json={'capability':'social.search','input':{'platform':platform,'query':'crm'},'routing':{'max_cost':cap}})
        assert r.status_code==403
    assert client.get('/v1/api-keys',headers=h).status_code==403


