from app.oauth import _consent_page


def test_consent_page_is_private_and_keeps_configuration_inert():
    response = _consent_page('</script><script>bad()</script>', {
        'client_id': 'test', 'redirect_uri': 'https://example.com/callback',
        'state': '</script><script>bad()</script>', 'scope': 'mcp',
    })
    assert response.headers['cache-control'] == 'no-store'
    page = response.body.decode()
    assert '</script><script>bad()' not in page
    assert 'rg_dashboard_key' in page
    assert "me.auth_kind !== 'session'" in page
    assert "saved.startsWith('rg_sess_')" in page
    assert "$('approve').onclick = () => decide(true)" in page


def test_session_reuse_browser_logic(tmp_path):
    import re
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("Node is required for browser session logic checks")
    page = _consent_page("FindUGC", {"client_id": "test", "scope": "mcp"}).body.decode()
    script = tmp_path / "consent.js"
    script.write_text(re.findall(r"<script>(.*?)</script>", page, re.S)[0])
    subprocess.run(["node", str(Path(__file__).with_name("oauth_session_reuse.cjs")), str(script)], check=True)
