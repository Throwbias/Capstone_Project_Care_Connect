from datetime import UTC, datetime

import jwt
import pytest

TOKEN_PATH = '/api/v1/auth/token'
USERNAME = 'synthetic.provider'
PASSWORD = 'synthetic-provider-password'
JWT_SETTINGS = {
    'CARECONNECT_JWT_SECRET': 'synthetic-verification-key-for-prototype-tests',
    'CARECONNECT_JWT_ISSUER': 'synthetic-issuer',
    'CARECONNECT_JWT_AUDIENCE': 'careconnect-test-api',
}


def _password_form(username=USERNAME, password=PASSWORD):
    return {'grant_type': 'password', 'username': username, 'password': password}


@pytest.fixture
def grant_enabled(monkeypatch):
    monkeypatch.setenv('CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT', '1')
    for name, value in JWT_SETTINGS.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def registered_provider(session):
    from app.auth import hash_password
    from app.models import AppUser, PrototypeCredential

    provider = AppUser(role='provider', is_active=True)
    session.add(provider)
    session.flush()
    salt, digest = hash_password(PASSWORD)
    session.add(PrototypeCredential(
        user_id=provider.id,
        username=USERNAME,
        password_salt=salt,
        password_digest=digest,
    ))
    session.commit()
    return provider


def test_prototype_password_grant_disabled_by_default(client, grant_enabled, monkeypatch):
    monkeypatch.delenv('CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT')

    response = client.post(TOKEN_PATH, data=_password_form())

    assert response.status_code == 503


def test_active_account_can_obtain_short_lived_bearer_token(client, grant_enabled, registered_provider):
    response = client.post(TOKEN_PATH, data=_password_form())

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['Pragma'] == 'no-cache'
    body = response.json()
    assert body['token_type'] == 'bearer'
    assert body['expires_in'] == 900
    claims = jwt.decode(
        body['access_token'],
        JWT_SETTINGS['CARECONNECT_JWT_SECRET'],
        algorithms=['HS256'],
        issuer=JWT_SETTINGS['CARECONNECT_JWT_ISSUER'],
        audience=JWT_SETTINGS['CARECONNECT_JWT_AUDIENCE'],
        options={'require': ['sub', 'exp', 'iat']},
    )
    assert claims['sub'] == str(registered_provider.id)
    assert claims['exp'] - claims['iat'] == 900
    assert claims['iat'] <= int(datetime.now(UTC).timestamp())


@pytest.mark.parametrize('condition', ['wrong_password', 'unknown_username', 'inactive_account'])
def test_invalid_credentials_share_one_grant_error(client, session, grant_enabled, registered_provider, condition):
    form = _password_form()
    if condition == 'wrong_password':
        form['password'] = 'invalid-input'
    if condition == 'unknown_username':
        form['username'] = 'unregistered.provider'
    if condition == 'inactive_account':
        registered_provider.is_active = False
        session.commit()

    response = client.post(TOKEN_PATH, data=form)

    assert response.status_code == 400
    assert response.json() == {'error': 'invalid_grant'}


def test_token_route_requires_password_grant_type(client, grant_enabled):
    form = _password_form()
    form.pop('grant_type')

    response = client.post(TOKEN_PATH, data=form)

    assert response.status_code == 422
