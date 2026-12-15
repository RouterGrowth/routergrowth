import re
from unittest.mock import patch

import pytest


def rpc(signed_up, method, params=None, path='/mcp/claude'):
    return signed_up['client'].post(path, headers=signed_up['headers'],
        json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}).json()['result']


@pytest.fixture()
def tables_on(monkeypatch):
    from app import mcp
    monkeypatch.setattr(mcp, '_tables_on', lambda *a: True)


def test_no_ai_media_and_no_purchases(signed_up, tables_on):
    names = {t['name'] for t in rpc(signed_up, 'tools/list')['tools']}
    assert not {n for n in names if n.startswith('creative_')}
    assert 'domain_register' not in names
    assert {'company_enrich', 'email_send', 'domain_search', 'email_warmup_start'} <= names
    openai = {t['name'] for t in rpc(signed_up, 'tools/list', path='/mcp/directory')['tools']}
    assert {'creative_image', 'domain_register'} <= openai


def test_excluded_operations_cannot_be_called(signed_up):
    from app import mcp
    for name in ['creative_image', 'creative_video', 'creative_speech', 'domain_register', 'run', 'batch_run']:
        with patch.object(mcp, '_call_tool') as execute:
            assert rpc(signed_up, 'tools/call', {'name': name, 'arguments': {'input': {}, 'max_cost': '1'}})['isError']
            execute.assert_not_called()
    pricing = next(t for t in rpc(signed_up, 'tools/list')['tools'] if t['name'] == 'get_operation_pricing')
    assert not {'creative_image', 'domain_register'} & set(pricing['inputSchema']['properties']['operation']['enum'])


def test_every_tool_is_annotated_and_named_within_limits(signed_up, tables_on):
    from jsonschema import Draft202012Validator
    for t in rpc(signed_up, 'tools/list')['tools']:
        assert len(t['name']) <= 64
        a = t['annotations']
        assert a['title'] == t['title'] and t['title']
        assert type(a['readOnlyHint']) is bool and type(a['destructiveHint']) is bool
        assert not (a['readOnlyHint'] and a['destructiveHint'])
        Draft202012Validator.check_schema(t['inputSchema'])
    tools = {t['name']: t for t in rpc(signed_up, 'tools/list')['tools']}
    for name in ['email_send', 'linkedin_invite', 'delete_table', 'domain_dns']:
        assert tools[name]['annotations']['destructiveHint'], name
    for name in ['list_runs', 'get_workspace_balance', 'list_tables']:
        assert tools[name]['annotations']['readOnlyHint'], name


def test_descriptions_are_descriptive_only(signed_up, tables_on):
    tools = rpc(signed_up, 'tools/list')['tools']
    names = {t['name'] for t in tools}
    banned = re.compile(r"\b(run it|call it|use it|before (calling|running|sending)|always|never|must|should|"
                        r"do not|don't|first run|check it|poll it|instead of|ask the user)\b", re.I)
    for t in tools:
        d = t['description']
        assert not banned.search(d), (t['name'], d)
        assert not re.search(r'\b[a-z]+\.[a-z_]+\b', d), (t['name'], d)
        assert not {n for n in names - {t['name']} if '_' in n and n in d}, (t['name'], d)
        assert len(d) <= 320, t['name']


def test_every_description_is_written_for_the_profile(signed_up, tables_on):
    from app import mcp_directory_claude as claude
    tools = rpc(signed_up, 'tools/list')['tools']
    plain = {t['name'] for t in tools if not re.match(r'(create|refresh)_.+_watch$', t['name'])}
    assert plain == set(claude.TEXT), (plain ^ set(claude.TEXT))
    for t in tools:
        if t['name'] in claude.TEXT:
            assert t['description'] == claude.TEXT[t['name']]


def test_instructions_leave_other_tools_alone(signed_up):
    from app import mcp_directory_claude as claude
    text = rpc(signed_up, 'initialize', {'protocolVersion': '2025-06-18'})['instructions']
    assert text == claude.INSTRUCTIONS
    assert 'only the tools' not in text.lower()
    assert 'sandbox' not in text.lower()


def test_auth_challenge_points_at_its_own_resource(client):
    r = client.post('/mcp/claude', json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
    assert r.status_code == 401
    assert '/.well-known/oauth-protected-resource/mcp/claude' in r.headers['www-authenticate']
    assert client.get('/.well-known/oauth-protected-resource/mcp/claude').json()['resource'].endswith('/mcp/claude')


def test_company_enrichment_runs_in_sandbox(signed_up):
    result = rpc(signed_up, 'tools/call', {'name': 'company_enrich',
                                           'arguments': {'input': {'domain': 'example.com'}, 'max_cost': '1'}})
    assert not result.get('isError'), result
    assert result['structuredContent']['run_id']


def test_deliverability_checks_are_one_operation_each(signed_up):
    from app import mcp
    tools = {t['name']: t for t in rpc(signed_up, 'tools/list')['tools']}
    wanted = {'email_domain_health', 'email_placement_test', 'email_placement_results',
              'email_blacklist_monitor_add', 'email_blacklist_monitor_remove', 'email_blacklist_status'}
    assert wanted <= set(tools) and 'email_blacklist_monitor' not in tools
    test = tools['email_placement_test']['inputSchema']['properties']['input']['properties']
    assert 'method' in test and not {'schedule', 'action', 'test_id'} & set(test)
    assert 'action' not in tools['email_blacklist_monitor_add']['inputSchema']['properties']['input']['properties']
    for name, action in (('email_blacklist_monitor_add', 'add'), ('email_blacklist_monitor_remove', 'remove')):
        with patch.object(mcp, '_call_tool', return_value={'content': [], 'isError': False}) as execute:
            rpc(signed_up, 'tools/call', {'name': name, 'arguments': {'input': {'domain': 'getacme.com'}, 'max_cost': '2'}})
        sent = execute.call_args
        assert 'email.blacklist_monitor' in str(sent) and f"'action': '{action}'" in str(sent), sent
    assert not tools['email_domain_health']['annotations'].get('destructiveHint')
    assert tools['email_blacklist_monitor_add']['annotations'].get('destructiveHint')
