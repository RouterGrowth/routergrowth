from tests.test_password_auth import signup

ANSWERS = {"role": "founder", "team_size": "solo", "use_case": "leads", "heard_from": "x"}


def test_profile_saved_once_and_shown_on_whoami(client):
    h = {"Authorization": "Bearer " + signup(client)["session_token"]}
    assert client.get('/v1/auth/whoami', headers=h).json()['session']['profile'] is None
    assert client.post('/v1/auth/profile', headers=h,
                       json={**ANSWERS, "role": "wizard"}).status_code == 400
    r = client.post('/v1/auth/profile', headers=h, json=ANSWERS)
    assert r.status_code == 200, r.text
    assert client.get('/v1/auth/whoami', headers=h).json()['session']['profile'] == {**ANSWERS, "company_website": None}


def test_profile_needs_a_dashboard_session(client):
    h = {"Authorization": "Bearer " + signup(client)["session_token"]}
    key = client.post('/v1/api-keys', headers=h, json={"name": "k"}).json()["api_key"]
    r = client.post('/v1/auth/profile', headers={"Authorization": "Bearer " + key},
                    json=ANSWERS)
    assert r.status_code == 403


def _who(client, h):
    return client.get('/v1/auth/whoami', headers=h).json()['session']


def test_a_personal_mailbox_is_asked_for_the_company_website(client):
    h = {"Authorization": "Bearer " + signup(client, "someone@gmail.com")["session_token"]}
    assert _who(client, h)['asks_company_website'] is True
    for bad in ("gmail.com", "not a site", "localhost"):
        r = client.post('/v1/auth/profile', headers=h, json={**ANSWERS, "company_website": bad})
        assert r.status_code == 400, bad
    r = client.post('/v1/auth/profile', headers=h, json={**ANSWERS, "company_website": "https://www.Acme.co.uk/about"})
    assert r.status_code == 200, r.text
    assert _who(client, h)['profile']['company_website'] == "acme.co.uk"


def test_the_website_question_can_be_skipped(client):
    h = {"Authorization": "Bearer " + signup(client, "someone@gmail.com")["session_token"]}
    assert client.post('/v1/auth/profile', headers=h, json=ANSWERS).status_code == 200
    assert _who(client, h)['profile']['company_website'] is None


def test_a_company_email_is_not_asked_and_its_domain_stands(client):
    h = {"Authorization": "Bearer " + signup(client, "person@acme.com")["session_token"]}
    assert _who(client, h)['asks_company_website'] is False
    assert client.post('/v1/auth/profile', headers=h, json={**ANSWERS, "company_website": "other.com"}).status_code == 200
    assert _who(client, h)['profile']['company_website'] is None




def test_use_case_takes_several_answers_in_order(client):
    h = {"Authorization": "Bearer " + signup(client)["session_token"]}
    for bad in ([], ["seo", "wizard"], 3):
        assert client.post('/v1/auth/profile', headers=h, json={**ANSWERS, "use_case": bad}).status_code == 400, bad
    r = client.post('/v1/auth/profile', headers=h, json={**ANSWERS, "use_case": ["seo", "leads", "seo"]})
    assert r.status_code == 200, r.text
    who = _who(client, h)
    assert who['profile']['use_case'] == "seo,leads"
    assert client.get('/v1/auth/whoami', headers=h).json()['first_job']['use_case'] == "seo"
