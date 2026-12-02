from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.main import app
from app.models import AppUser, AuditEvent, Patient, ProviderAssignment
from app.provider_access import get_decision_clock
from test_care_plan_api import bearer_headers

NOW = datetime(2026, 6, 5, 12, tzinfo=UTC)
ASSIGNMENTS = '/api/v1/patients/{patient_id}/provider-assignments'


@pytest.fixture
def administrator_scope(session, monkeypatch, bearer_headers):
    clock = [NOW]
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: clock[0])
    admin = AppUser(role='admin', is_active=True)
    provider = AppUser(role='provider', is_active=True)
    inactive = AppUser(role='provider', is_active=False)
    patients = [
        Patient(record_number=number, first_name='Synthetic', last_name=number, date_of_birth=date(1980, 1, 1))
        for number in ('ASSIGN-1', 'ASSIGN-2')
    ]
    session.add_all([admin, provider, inactive, *patients])
    session.flush()
    scope = {
        'admin_id': admin.id,
        'admin': bearer_headers(admin.id),
        'provider': bearer_headers(provider.id),
        'provider_id': provider.id,
        'inactive_id': inactive.id,
        'patient_ids': [patient.id for patient in patients],
        'clock': clock,
    }
    session.commit()
    return scope


def test_assignment_admin_requires_authentication(client):
    assert client.get(ASSIGNMENTS.format(patient_id=uuid4())).status_code == 401


def test_provider_cannot_manage_assignments(client, session, administrator_scope):
    scope = administrator_scope
    url = ASSIGNMENTS.format(patient_id=scope['patient_ids'][0])
    body = {'provider_id': str(scope['provider_id']), 'starts_at': NOW.isoformat()}
    assert client.post(url, headers=scope['provider'], json=body).status_code == 403
    assert client.get(url, headers=scope['provider']).status_code == 403
    with Session(session.get_bind()) as fresh:
        assert not fresh.scalars(select(ProviderAssignment)).all()
        denied = fresh.scalars(select(AuditEvent).where(AuditEvent.result == 'denied')).all()
        assert {event.action for event in denied} == {'provider_assignment.grant', 'provider_assignment.list'}


def test_admin_grant_retry_and_end_for_freshly_checked_provider(
    client, session, administrator_scope,
):
    scope = administrator_scope
    patient_id = scope['patient_ids'][0]
    url = ASSIGNMENTS.format(patient_id=patient_id)
    body = {'provider_id': str(scope['provider_id']), 'starts_at': '2026-06-05T07:00:00-05:00'}
    granted = client.post(url, headers=scope['admin'], json=body)
    assert granted.status_code == 201, granted.text
    record = granted.json()
    assert datetime.fromisoformat(record['starts_at']) == NOW
    assert record['ends_at'] is None
    assert record['patient_id'] == str(patient_id)

    retried = client.post(url, headers=scope['admin'], json=body)
    assert retried.status_code == 200
    assert retried.json()['id'] == record['id']
    listed = client.get(url, headers=scope['admin'])
    assert listed.status_code == 200
    assert [assignment['id'] for assignment in listed.json()] == [record['id']]

    end = NOW + timedelta(hours=1)
    item = f"{url}/{record['id']}"
    ended = client.patch(item, headers=scope['admin'], json={'ends_at': end.isoformat()})
    assert ended.status_code == 200, ended.text
    assert datetime.fromisoformat(ended.json()['ends_at']) == end
    extension = client.patch(
        item, headers=scope['admin'], json={'ends_at': (end + timedelta(hours=1)).isoformat()},
    )
    assert extension.status_code == 409
    assert client.post(url, headers=scope['admin'], json=body).status_code == 409

    vital = {'value': 70, 'measured_at': NOW.isoformat()}
    vital_url = f'/api/v1/patients/{patient_id}/vital-signs'
    assert client.post(vital_url, headers=scope['provider'], json=vital).status_code == 201
    scope['clock'][0] = end
    assert client.post(vital_url, headers=scope['provider'], json=vital).status_code == 403

    with Session(session.get_bind()) as fresh:
        assignment = fresh.scalars(select(ProviderAssignment)).one()
        assert assignment.id == UUID(record['id'])
        assert assignment.ends_at == end
        event = fresh.scalars(select(AuditEvent).where(AuditEvent.request_id == UUID(ended.headers['X-Request-ID']))).one()
        assert (event.actor_id, event.patient_id, event.action, event.result) == (
            scope['admin_id'], patient_id, 'provider_assignment.end', 'ended',
        )


def test_admin_revocation_is_scoped_and_idempotent(client, session, administrator_scope):
    scope = administrator_scope
    patient_id, other_id = scope['patient_ids']
    base = ASSIGNMENTS.format(patient_id=patient_id)
    granted = client.post(
        base, headers=scope['admin'],
        json={'provider_id': str(scope['provider_id']), 'starts_at': NOW.isoformat()},
    )
    assignment_id = granted.json()['id']
    cohort = client.get('/api/v1/providers/cohort-risk', headers=scope['provider']).json()
    assert [patient['patient_id'] for patient in cohort['patients']] == [str(patient_id)]
    wrong = ASSIGNMENTS.format(patient_id=other_id)
    assert client.put(f'{wrong}/{assignment_id}/revocation', headers=scope['admin']).status_code == 404
    assert client.patch(
        f'{wrong}/{assignment_id}', headers=scope['admin'],
        json={'ends_at': (NOW + timedelta(days=1)).isoformat()},
    ).status_code == 404

    item = f'{base}/{assignment_id}'
    assert client.put(f'{item}/revocation', headers=scope['provider']).status_code == 403
    assert client.patch(
        item, headers=scope['provider'], json={'ends_at': (NOW + timedelta(days=1)).isoformat()},
    ).status_code == 403
    assert client.put(f'{item}/revocation', headers=scope['admin']).status_code == 200
    scope['clock'][0] = NOW + timedelta(minutes=5)
    repeated = client.put(f'{item}/revocation', headers=scope['admin'])
    assert repeated.status_code == 200
    assert datetime.fromisoformat(repeated.json()['revoked_at']) == NOW
    stale_grant = client.post(
        base, headers=scope['admin'],
        json={'provider_id': str(scope['provider_id']), 'starts_at': NOW.isoformat()},
    )
    assert stale_grant.status_code == 409
    assert client.patch(
        item, headers=scope['admin'], json={'ends_at': (NOW + timedelta(days=1)).isoformat()},
    ).status_code == 409
    response = client.post(
        f'/api/v1/patients/{patient_id}/vital-signs',
        headers=scope['provider'], json={'value': 70, 'measured_at': NOW.isoformat()},
    )
    assert response.status_code == 403
    assert client.get('/api/v1/providers/cohort-risk', headers=scope['provider']).json()['patients'] == []
    assert client.get('/api/v1/patients', headers=scope['provider']).json() == []
    with Session(session.get_bind()) as fresh:
        assert fresh.scalars(select(ProviderAssignment)).one().revoked_at == NOW
        events = fresh.scalars(select(AuditEvent).where(
            AuditEvent.action == 'provider_assignment.revoke', AuditEvent.result.in_(('revoked', 'unchanged')),
        )).all()
        assert {event.result for event in events} == {'revoked', 'unchanged'}


def test_grant_rejects_inactive_provider_unknown_patient_and_invalid_dates(client, administrator_scope):
    scope = administrator_scope
    url = ASSIGNMENTS.format(patient_id=scope['patient_ids'][0])
    body = {'provider_id': str(scope['provider_id']), 'starts_at': NOW.isoformat()}
    assert client.post(url, headers=scope['admin'], json={**body, 'provider_id': str(scope['inactive_id'])}).status_code == 404
    assert client.post(ASSIGNMENTS.format(patient_id=uuid4()), headers=scope['admin'], json=body).status_code == 404
    assert client.post(url, headers=scope['admin'], json={**body, 'ends_at': NOW.isoformat()}).status_code == 422
    assert client.post(
        url, headers=scope['admin'], json={**body, 'starts_at': NOW.replace(tzinfo=None).isoformat()},
    ).status_code == 422
