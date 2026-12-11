from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone


def token_from(response):
    assert response.status_code == 200, response.text
    return parse_qs(urlparse(response.json()["dev_link"]).fragment)["password_token"][0]


def signup(client, email="person@example.com"):
    token = token_from(client.post('/v1/auth/password/request-link', json={"email":email,"purpose":"signup"}))
    r = client.post('/v1/auth/password/complete', json={"token":token,"password":"first-password","organization_name":"Acme"})
    assert r.status_code == 200, r.text
    return r.json()


def test_password_signup_then_login(client):
    result = signup(client)
    assert result['created'] is True
    r = client.post('/v1/auth/sign-in', json={"email":"person@example.com","password":"first-password"})
    assert r.status_code == 200
    h={"Authorization":"Bearer "+r.json()['session_token']}
    assert client.get('/v1/wallet',headers=h).json()['balance']=='1'


def test_reset_replay_and_session_revocation(client):
    original=signup(client)
    from app.db import SessionLocal
    from app.models import PasswordLink
    with SessionLocal() as db:
        db.query(PasswordLink).update({'created_at':datetime.now(timezone.utc)-timedelta(minutes=2)})
        db.commit()
    token=token_from(client.post('/v1/auth/password/request-link',json={'email':'person@example.com','purpose':'reset'}))
    r=client.post('/v1/auth/password/complete',json={'token':token,'password':'new-password'})
    assert r.status_code==200 and r.json()['created'] is False
    assert r.json()['organization']==original['organization']
    assert client.get('/v1/auth/whoami',headers={'Authorization':'Bearer '+original['session_token']}).status_code==401
    assert client.post('/v1/auth/sign-in',json={'email':'person@example.com','password':'first-password'}).status_code==401
    assert client.post('/v1/auth/sign-in',json={'email':'person@example.com','password':'new-password'}).status_code==200
    assert client.post('/v1/auth/password/complete',json={'token':token,'password':'other-password'}).status_code==400


def test_unknown_email_and_cooldown_generic(client):
    unknown=client.post('/v1/auth/password/request-link',json={'email':'unknown@example.com','purpose':'reset'})
    assert unknown.status_code==200 and 'dev_link' not in unknown.json()
    r=client.post('/v1/auth/password/request-link',json={'email':'new@example.com','purpose':'signup'})
    assert 'dev_link' in r.json()
    again=client.post('/v1/auth/password/request-link',json={'email':'new@example.com','purpose':'signup'})
    assert again.json()==unknown.json()


def test_expired_and_short_password(client):
    token=token_from(client.post('/v1/auth/password/request-link',json={'email':'new@example.com','purpose':'signup'}))
    assert client.post('/v1/auth/password/complete',json={'token':token,'password':'short'}).status_code==400
    from app.db import SessionLocal
    from app.models import PasswordLink, User
    with SessionLocal() as db:
        db.query(PasswordLink).update({'expires_at':datetime.now(timezone.utc)-timedelta(minutes=1)})
        db.commit()
    assert client.post('/v1/auth/password/complete',json={'token':token,'password':'long-password'}).status_code==400
    with SessionLocal() as db:
        assert db.query(User).count()==0


def test_email_failure_does_not_save_link(client,monkeypatch):
    from app.config import get_settings
    from app import password_auth
    from app.errors import err
    monkeypatch.setattr(get_settings(),'resend_api_key','test-only')
    def fail(*args,**kwargs): raise err('email_send_failed','Please try again')
    monkeypatch.setattr(password_auth,'send_password_link',fail)
    assert client.post('/v1/auth/password/request-link',json={'email':'new@example.com','purpose':'signup'}).status_code>=400
    from app.db import SessionLocal
    from app.models import PasswordLink
    with SessionLocal() as db: assert db.query(PasswordLink).count()==0


def instant_signup(client, email="person@example.com", password="first-password"):
    return client.post('/v1/auth/password/signup', json={"email": email, "password": password})


def test_instant_signup_needs_no_email(client):
    r = instant_signup(client)
    assert r.status_code == 200, r.text
    assert r.json()['created'] is True
    h = {"Authorization": "Bearer " + r.json()['session_token']}
    assert client.get('/v1/wallet', headers=h).json()['balance'] == '0'
    assert client.post('/v1/auth/sign-in', json={"email": "person@example.com", "password": "first-password"}).status_code == 200
    from app.db import SessionLocal
    from app.models import PasswordLink, AuthCode
    with SessionLocal() as db:
        assert db.query(PasswordLink).count() == 0 and db.query(AuthCode).count() == 0


def test_instant_signup_rejects_taken_email_and_short_password(client):
    assert instant_signup(client, password="short").status_code == 400
    assert instant_signup(client).status_code == 200
    again = instant_signup(client, email="Person@Example.com", password="other-password")
    assert again.status_code == 409 and again.json()['error']['code'] == 'account_exists'


def test_reset_link_proves_inbox_and_revokes_squatter_keys(client):
    squatter = instant_signup(client).json()
    h = {"Authorization": "Bearer " + squatter['session_token']}
    assert client.post('/v1/api-keys', headers=h, json={"name": "squat", "environment": "test"}).status_code == 200
    token = token_from(client.post('/v1/auth/password/request-link', json={'email': 'person@example.com', 'purpose': 'reset'}))
    owner = client.post('/v1/auth/password/complete', json={'token': token, 'password': 'owner-password'})
    assert owner.status_code == 200
    assert client.get('/v1/auth/whoami', headers=h).status_code == 401
    assert client.post('/v1/auth/sign-in', json={'email': 'person@example.com', 'password': 'first-password'}).status_code == 401
    from app.db import SessionLocal
    from app.models import ApiKey, User
    with SessionLocal() as db:
        assert all(k.revoked_at is not None for k in db.query(ApiKey).all())
        assert db.query(User).one().email_unverified_at is None


def test_emailed_code_proves_inbox_and_drops_squatter_password(client):
    squatter = instant_signup(client).json()
    code = client.post('/v1/auth/request-code', json={'email': 'person@example.com'}).json()['dev_code']
    owner = client.post('/v1/auth/verify-code', json={'email': 'person@example.com', 'code': code})
    assert owner.status_code == 200 and owner.json()['organization'] == squatter['organization']
    assert client.get('/v1/auth/whoami', headers={'Authorization': 'Bearer ' + squatter['session_token']}).status_code == 401
    assert client.post('/v1/auth/sign-in', json={'email': 'person@example.com', 'password': 'first-password'}).status_code == 401
    assert client.get('/v1/auth/whoami', headers={'Authorization': 'Bearer ' + owner.json()['session_token']}).status_code == 200


def _run(client, h):
    return client.post('/v1/run', headers=h, json={"capability": "seo.serp", "input": {"keyword": "crm"}})




def test_a_top_up_unlocks_without_the_signup_credit(client):
    s = instant_signup(client).json()
    h = {"Authorization": "Bearer " + s['session_token']}
    from app import billing
    from app.db import SessionLocal
    with SessionLocal() as db:
        billing.credit(db, billing.get_or_create_wallet(db, s['organization']['id']).id, 10_000_000, "topup",
                       note="card top-up")
    me = client.get('/v1/auth/whoami', headers=h).json()
    assert me['locked'] is False and me['session']['email_verified'] is False
    assert _run(client, h).json()['status'] == 'succeeded'
    from app.models import WalletLedgerEntry
    with SessionLocal() as db:
        assert db.query(WalletLedgerEntry).filter_by(type="promotional_credit").count() == 0


def test_an_outside_proof_grants_the_deferred_credit_once(client):
    squatter = instant_signup(client).json()
    token = token_from(client.post('/v1/auth/password/request-link', json={'email': 'person@example.com', 'purpose': 'reset'}))
    owner = client.post('/v1/auth/password/complete', json={'token': token, 'password': 'owner-password'}).json()
    h = {"Authorization": "Bearer " + owner['session_token']}
    assert owner['organization'] == squatter['organization']
    assert client.get('/v1/wallet', headers=h).json()['balance'] == '1'
    assert client.get('/v1/auth/whoami', headers=h).json()['locked'] is False
    code = client.post('/v1/auth/request-code', json={'email': 'person@example.com'}).json()['dev_code']
    assert client.post('/v1/auth/verify-code', json={'email': 'person@example.com', 'code': code}).status_code == 200
    assert client.get('/v1/wallet', headers=h).json()['balance'] == '1'


def test_emailed_code_sign_in_grants_the_deferred_credit(client):
    instant_signup(client)
    code = client.post('/v1/auth/request-code', json={'email': 'person@example.com'}).json()['dev_code']
    owner = client.post('/v1/auth/verify-code', json={'email': 'person@example.com', 'code': code}).json()
    assert owner['promotional_credit'] == {"amount": "1", "currency": "USD"}
    assert client.get('/v1/wallet', headers={"Authorization": "Bearer " + owner['session_token']}).json()['balance'] == '1'
