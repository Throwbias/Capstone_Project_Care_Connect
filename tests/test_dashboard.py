import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from app.auth import hash_password
from app.dose_models import AdherenceAlert, MedicationDose
from app.main import app
from app.models import AppUser, CarePlan, Medication, Patient, PrototypeCredential, ProviderAssignment, VitalSigns
from app.provider_access import get_decision_clock

NOW = datetime(2026, 11, 25, 17, tzinfo=UTC)
CREDENTIALS = {'username': 'synthetic-dashboard-provider', 'password': 'synthetic-dashboard-test-password'}
DASH = '/dashboard'
COOKIE_NAME = 'careconnect_dashboard'
OUTPUTS = [
    {'id': 'risk-counts', 'property': 'figure'},
    {'id': 'risk-patient', 'property': 'options'},
    {'id': 'risk-patient', 'property': 'value'},
    {'id': 'risk-cohort', 'property': 'children'},
    {'id': 'risk-summary', 'property': 'children'},
    {'id': 'risk-alerts', 'property': 'children'},
    {'id': 'risk-status', 'property': 'children'},
    {'id': 'risk-render-stamp', 'property': 'data'},
]


@pytest.fixture
def dashboard_identity(session, monkeypatch):
    monkeypatch.setenv('CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT', '1')
    monkeypatch.setenv('CARECONNECT_JWT_SECRET', 'synthetic-dashboard-test-signing-key-long-enough')
    monkeypatch.setenv('CARECONNECT_JWT_ISSUER', 'https://issuer.test')
    monkeypatch.setenv('CARECONNECT_JWT_AUDIENCE', 'synthetic-test-api')
    monkeypatch.delenv('CARECONNECT_ADHERENCE_THRESHOLD', raising=False)
    monkeypatch.delenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: NOW)

    provider = AppUser(role='provider', is_active=True)
    outsider = AppUser(role='patient', is_active=True)
    session.add_all([provider, outsider])
    session.flush()
    salt, digest = hash_password(CREDENTIALS['password'])
    session.add_all([
        PrototypeCredential(user_id=provider.id, username=CREDENTIALS['username'], password_salt=salt, password_digest=digest),
        PrototypeCredential(user_id=outsider.id, username='synthetic-patient', password_salt=salt, password_digest=digest),
    ])
    provider_id = provider.id
    session.commit()
    return provider_id


@pytest.fixture
def dashboard_cohort(session, dashboard_identity):
    assigned = Patient(record_number='DASH-1', first_name='Synthetic', last_name='Assigned', date_of_birth=date(1980, 1, 1))
    unassigned = Patient(record_number='DASH-PRIVATE', first_name='Synthetic', last_name='Unassigned', date_of_birth=date(1980, 1, 1))
    session.add_all([assigned, unassigned])
    session.flush()
    patient_id, other_id = assigned.id, unassigned.id
    session.add(ProviderAssignment(
        provider_id=dashboard_identity, patient_id=patient_id, starts_at=NOW - timedelta(days=30),
    ))
    for days_ago in (11, 1):
        session.add(VitalSigns(
            patient_id=patient_id, kind='heart_rate', unit='bpm',
            measured_at=NOW - timedelta(days=days_ago), value=60,
        ))
    plan = CarePlan(patient_id=patient_id, title='Fictional dashboard plan', starts_on=date(2026, 11, 1))
    session.add(plan)
    session.flush()
    medication = Medication(
        patient_id=patient_id, care_plan_id=plan.id, name='Fictional medication',
        dose_amount=1, dose_unit='unit', route='oral',
        frequency='explicitly scheduled', starts_on=date(2026, 11, 1),
    )
    session.add(medication)
    session.flush()
    due = NOW - timedelta(days=1)
    session.add(MedicationDose(medication_id=medication.id, scheduled_at=due, status='taken', recorded_at=due))
    alert = AdherenceAlert(
        patient_id=patient_id, streak_started_on=date(2026, 11, 2),
        streak_through_on=date(2026, 11, 9), threshold_percent=80,
    )
    session.add_all([
        alert,
        AdherenceAlert(
            patient_id=other_id, streak_started_on=date(2026, 11, 2),
            streak_through_on=date(2026, 11, 9), threshold_percent=80,
        ),
    ])
    session.flush()
    alert_id = alert.id
    session.commit()
    return str(patient_id), str(other_id), str(alert_id)


def _sign_in(client, credentials=CREDENTIALS, headers=None):
    return client.post(f'{DASH}/sign-in', data=credentials, headers=headers, follow_redirects=False)


def _api_headers(client, credentials=CREDENTIALS):
    response = client.post('/api/v1/auth/token', data={'grant_type': 'password', **credentials})
    assert response.status_code == 200
    token = response.json()['access_token']
    return {'Authorization': f'Bearer {token}'}


def _refresh(client, tick=0, selected=None, stamp=None):
    dependencies = client.get(f'{DASH}/_dash-dependencies').json()
    callback = next(dependency for dependency in dependencies if 'risk-counts.figure' in dependency['output'])
    payload = {
        'output': callback['output'],
        'outputs': OUTPUTS,
        'inputs': [
            {'id': 'risk-refresh', 'property': 'n_intervals', 'value': tick},
            {'id': 'risk-patient', 'property': 'value', 'value': selected},
        ],
        'state': [{'id': 'risk-render-stamp', 'property': 'data', 'value': stamp}],
        'changedPropIds': ['risk-refresh.n_intervals'],
    }
    response = client.post(
        f'{DASH}/_dash-update-component', content=json.dumps(payload), headers={'Content-Type': 'application/json'},
    )
    assert response.status_code == 200
    return response.json()['response']


def test_dashboard_routes_and_callbacks_require_authentication(client):
    page = client.get(f'{DASH}/', follow_redirects=False)
    assert page.status_code == 303
    assert page.headers['location'] == f'{DASH}/sign-in'
    assert client.get(f'{DASH}/_dash-layout').status_code == 401
    assert client.get(f'{DASH}/_dash-dependencies').status_code == 401
    assert client.post(f'{DASH}/_dash-update-component', json={}).status_code == 401


def test_sign_in_rejects_non_provider_and_cross_site_requests(client, dashboard_identity):
    other_role = _sign_in(client, {**CREDENTIALS, 'username': 'synthetic-patient'})
    assert other_role.status_code == 403
    assert COOKIE_NAME not in client.cookies
    assert _sign_in(client, headers={'Origin': 'https://untrusted.example'}).status_code == 403
    assert _sign_in(client).status_code == 303
    assert client.get(f'{DASH}/').status_code == 200
    assert client.post(
        f'{DASH}/_dash-update-component', headers={'Origin': 'https://untrusted.example'}, json={},
    ).status_code == 403


def test_login_uses_opaque_scoped_cookie_and_sign_out_revokes_it(client, dashboard_identity):
    signed_in = _sign_in(client)
    assert signed_in.status_code == 303
    assert signed_in.headers['location'] == f'{DASH}/'
    cookie_header = signed_in.headers['set-cookie'].lower()
    assert 'httponly' in cookie_header
    assert 'path=/dashboard' in cookie_header
    assert 'samesite=strict' in cookie_header
    session_id = client.cookies[COOKIE_NAME]
    assert '.' not in session_id
    layout = client.get(f'{DASH}/_dash-layout')
    assert layout.status_code == 200 and layout.headers['cache-control'] == 'no-store'
    assert session_id not in layout.text
    assert '"interval":5000' in layout.text
    assert client.post(f'{DASH}/sign-out', follow_redirects=False).status_code == 303
    assert client.get(
        f'{DASH}/_dash-layout', headers={'Cookie': f'{COOKIE_NAME}={session_id}'},
    ).status_code == 401


def test_dashboard_refreshes_real_scores_retains_selection_and_scopes_alerts(client, dashboard_cohort):
    patient_id, other_id, alert_id = dashboard_cohort
    assert _sign_in(client).status_code == 303
    headers = _api_headers(client)
    initial = _refresh(client, selected=patient_id)
    assert initial['risk-counts']['figure']['data'][0]['y'] == [0, 0, 1, 0]
    assert initial['risk-patient']['value'] == patient_id
    assert '60 bpm' in json.dumps(initial['risk-summary']['children'])
    assert 'Adherence below 80%' in json.dumps(initial['risk-alerts']['children'])
    assert 'DASH-PRIVATE' not in json.dumps(initial)

    # A forged selection is ignored as the API supplies only the current assignment.
    assert _refresh(client, selected=other_id)['risk-patient']['value'] is None

    recorded = client.post(
        f'/api/v1/patients/{patient_id}/vital-signs',
        json={'measured_at': NOW.isoformat(), 'value': 100}, headers=headers,
    )
    assert recorded.status_code == 201
    acknowledged = client.put(
        f'/api/v1/patients/{patient_id}/adherence/alerts/{alert_id}/acknowledgement',
        headers=headers,
    )
    assert acknowledged.status_code == 200

    updated = _refresh(client, tick=1, selected=patient_id, stamp=initial['risk-render-stamp']['data'])
    assert updated['risk-counts']['figure']['data'][0]['y'] == [0, 1, 0, 0]
    assert updated['risk-patient']['value'] == patient_id
    assert 'Moderate' in json.dumps(updated['risk-cohort']['children'])
    assert '80 bpm' in json.dumps(updated['risk-summary']['children'])
    assert 'No open alerts' in json.dumps(updated['risk-alerts']['children'])


def test_unchanged_dashboard_poll_refreshes_status_without_resending_cohort(client, dashboard_cohort):
    patient_id, _, _ = dashboard_cohort
    assert _sign_in(client).status_code == 303
    initial = _refresh(client, selected=patient_id)
    stamp = initial['risk-render-stamp']['data']

    unchanged = _refresh(client, tick=1, selected=patient_id, stamp=stamp)
    assert unchanged == {'risk-status': initial['risk-status']}

    fresh_tab = _refresh(client, tick=1, selected=patient_id)
    assert fresh_tab['risk-patient']['value'] == patient_id
    assert fresh_tab['risk-render-stamp']['data'] == stamp

    malformed = _refresh(client, tick=2, selected=patient_id, stamp=chr(0xD800) * len(stamp))
    assert malformed['risk-patient']['value'] == patient_id
    assert malformed['risk-render-stamp']['data'] == stamp


def test_dashboard_clears_the_cohort_when_provider_access_is_revoked(
    client, session, dashboard_identity, dashboard_cohort,
):
    patient_id, _, _ = dashboard_cohort
    assert _sign_in(client).status_code == 303
    initial = _refresh(client, selected=patient_id)
    assert initial['risk-patient']['value'] == patient_id

    session.get(AppUser, dashboard_identity).is_active = False
    session.commit()

    revoked = _refresh(client, tick=1, selected=patient_id, stamp=initial['risk-render-stamp']['data'])
    assert revoked['risk-render-stamp']['data'] is None
    assert revoked['risk-patient'] == {'options': [], 'value': None}
    assert 'Provider access is unavailable' in revoked['risk-status']['children']
    assert 'DASH-1' not in json.dumps(revoked)


def test_dashboard_removes_a_revoked_assignment_on_refresh(client, session, dashboard_cohort):
    patient_id, _, _ = dashboard_cohort
    assignment_id = session.scalar(select(ProviderAssignment.id).where(ProviderAssignment.patient_id == UUID(patient_id)))
    admin = AppUser(role='admin', is_active=True)
    session.add(admin)
    session.flush()
    credentials = {'username': 'synthetic-dashboard-admin', 'password': CREDENTIALS['password']}
    salt, digest = hash_password(credentials['password'])
    session.add(PrototypeCredential(
        user_id=admin.id, username=credentials['username'], password_salt=salt, password_digest=digest,
    ))
    session.commit()

    assert _sign_in(client).status_code == 303
    initial = _refresh(client, selected=patient_id)
    assert initial['risk-patient']['value'] == patient_id
    assert 'DASH-1' in json.dumps(initial['risk-cohort']['children'])

    response = client.put(
        f'/api/v1/patients/{patient_id}/provider-assignments/{assignment_id}/revocation',
        headers=_api_headers(client, credentials),
    )
    assert response.status_code == 200

    refreshed = _refresh(client, tick=1, selected=patient_id, stamp=initial['risk-render-stamp']['data'])
    assert refreshed['risk-patient'] == {'options': [], 'value': None}
    assert refreshed['risk-status']['children'].startswith('Updated ')
    assert 'DASH-1' not in json.dumps(refreshed['risk-cohort']['children'])
    assert 'Adherence below 80%' not in json.dumps(refreshed['risk-alerts']['children'])
