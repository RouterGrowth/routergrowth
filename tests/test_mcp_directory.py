from unittest.mock import patch


def rpc(signed_up, method, params=None):
    return signed_up['client'].post('/mcp/directory', headers=signed_up['headers'],
        json={'jsonrpc':'2.0','id':1,'method':method,'params':params or {}}).json()['result']


def test_directory_exposes_explicit_operations_and_leaves_legacy(signed_up):
    from jsonschema import Draft202012Validator
    tools = rpc(signed_up,'tools/list')['tools']
    names = {t['name'] for t in tools}
    assert {'company_enrich','email_send','domain_register','email_warmup_start','email_warmup_resume','email_warmup_pause','email_warmup_stop','create_company_jobs_watch','refresh_company_jobs_watch'} <= names
    assert not {'run','batch_run','watch','table_write','discover','inspect'} & names
    assert len(names) == len(tools)
    for t in tools:
        Draft202012Validator.check_schema(t['inputSchema'])
        assert t['inputSchema']['additionalProperties'] is False
        assert all(type(v) is bool for v in t['annotations'].values())
    old = signed_up['client'].post('/mcp', headers=signed_up['headers'],
         json={'jsonrpc':'2.0','id':1,'method':'tools/list'}).json()['result']['tools']
    assert 'run' in {t['name'] for t in old}


def test_directory_dispatch_cannot_change_capability_or_endpoint(signed_up):
    from app import mcp
    for args in [
        {'input':{'domain':'example.com'},'max_cost':'0.1','capability':'email.send'},
        {'input':{'domain':'example.com','endpoint':'/send'},'max_cost':'0.1'},
        {'input':{'domain':'example.com'},'max_cost':'-1'},
        {'input':{},'max_cost':'0.1'},
    ]:
        with patch.object(mcp, '_call_tool') as execute:
            assert rpc(signed_up,'tools/call',{'name':'company_enrich','arguments':args})['isError']
            execute.assert_not_called()
    with patch.object(mcp,'_call_tool',return_value={'content':[]}) as execute:
        rpc(signed_up,'tools/call',{'name':'company_enrich','arguments':{'input':{'domain':'example.com'},'max_cost':'0.1'}})
        assert execute.call_args.args[0] == 'run'
        assert execute.call_args.args[1]['capability'] == 'company.enrich'
        assert execute.call_args.args[1]['allow_fallback'] is True


def test_directory_rejects_unlisted_legacy_tools(signed_up):
    for name in ['run','batch_run','watch','table_write','create_trial']:
        assert rpc(signed_up,'tools/call',{'name':name,'arguments':{}})['isError']


def test_table_operations_are_independent_and_fixed(signed_up, monkeypatch):
    from app import mcp
    monkeypatch.setattr(mcp,'_tables_on',lambda *a:True)
    tools = {t['name']:t for t in rpc(signed_up,'tools/list')['tools']}
    assert {'create_table','delete_table','upsert_table_rows','suppress_contacts','unsuppress_contacts'} <= tools.keys()
    assert tools['delete_table']['annotations']['destructiveHint']
    assert not tools['list_tables']['annotations']['openWorldHint']
    with patch.object(mcp,'_call_tool',return_value={'content':[]}) as execute:
        rpc(signed_up,'tools/call',{'name':'suppress_contacts','arguments':{'subjects':['demo@example.com']}})
        assert execute.call_args.args[1]['action'] == 'suppress'
    for args in [{'table':'demo','confirm':False},{'table':'demo','confirm':True,'action':'upsert'}]:
        assert rpc(signed_up,'tools/call',{'name':'delete_table','arguments':args})['isError']


def test_watch_refresh_rejects_cross_operation_and_uncapped_watch(signed_up):
    from types import SimpleNamespace
    from app.api import v1
    for w in [SimpleNamespace(capability='email.send', endpoint=None),
              SimpleNamespace(capability='company.jobs',endpoint=None,routing_opts={}),
              SimpleNamespace(capability='company.jobs',endpoint=None,routing_opts={'max_cost':'10'})]:
        with patch.object(v1,'_watch_or_404',return_value=w), patch.object(v1,'refresh_watch') as refresh:
            result=rpc(signed_up,'tools/call',{'name':'refresh_company_jobs_watch','arguments':{'watch_id':'w','max_cost':'0.1'}})
            assert result['isError']
            refresh.assert_not_called()


def test_directory_requires_auth(client):
    assert client.post('/mcp/directory',json={'jsonrpc':'2.0','id':1,'method':'tools/list'}).status_code == 401


def test_directory_oauth_resource_matches_endpoint(client):
    r=client.post('/mcp/directory',json={'jsonrpc':'2.0','id':1,'method':'initialize'})
    assert '/.well-known/oauth-protected-resource/mcp/directory' in r.headers['www-authenticate']
    assert client.get('/.well-known/oauth-protected-resource/mcp/directory').json()['resource'].endswith('/mcp/directory')


def test_directory_company_enrichment_runs_in_sandbox(signed_up):
    result=rpc(signed_up,'tools/call',{'name':'company_enrich','arguments':{'input':{'domain':'example.com'},'max_cost':'1'}})
    assert not result.get('isError'), result
    assert result['structuredContent']['run_id']


def test_directory_instructions_promise_no_sandbox():
    from app import mcp_directory
    assert 'sandbox' not in mcp_directory.INSTRUCTIONS.lower()
