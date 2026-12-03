from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.main import app
from app.models import AppUser, AuditEvent, Patient, ProviderAssignment
from app.provider_access import get_decision_clock
from test_care_plan_api import bearer_headers

PATIENTS = '/api/v1/patients'
NOW = datetime(2026, 6, 10, 5, tzinfo=UTC)


def test_original_patient_routes_require_authentication(client):
    patient_url = f'{PATIENTS}/{uuid4()}'
    attempts = [
        client.get(PATIENTS),
        client.post(PATIENTS, json={
            'record_number': 'DEMO-AUTH', 'first_name': 'Synthetic', 'last_name': 'Patient',
            'date_of_birth': '1980-01-01',
        }),
        client.get(patient_url),
        client.patch(patient_url, json={'email': 'synthetic@example.org'}),
        client.delete(patient_url),
    ]
    assert [attempt.status_code for attempt in attempts] == [401] * len(attempts)


@pytest.fixture
def registry(session, monkeypatch, bearer_headers):
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: NOW)
    admin = AppUser(role='admin', is_active=True)
    provider = AppUser(role='provider', is_active=True)
    another_provider = AppUser(role='provider', is_active=True)
    session.add_all([admin, provider, another_provider])
    records = {
        key: Patient(record_number=key, first_name='Synthetic', last_name=key, date_of_birth=date(1980, 1, 1))
        for key in ('DEMO-OTHER', 'DEMO-ASSIGNED', 'DEMO-EXPIRED', 'DEMO-FUTURE')
    }
    session.add_all(records.values())
    session.flush()
    session.add_all([
        ProviderAssignment(provider_id=another_provider.id, patient_id=records['DEMO-OTHER'].id, starts_at=NOW),
        ProviderAssignment(provider_id=provider.id, patient_id=records['DEMO-ASSIGNED'].id, starts_at=NOW),
        ProviderAssignment(
            provider_id=provider.id, patient_id=records['DEMO-EXPIRED'].id,
            starts_at=NOW - timedelta(days=1), ends_at=NOW,
        ),
        ProviderAssignment(
            provider_id=provider.id, patient_id=records['DEMO-FUTURE'].id,
            starts_at=NOW + timedelta(seconds=1),
        ),
    ])
    ids = {key: row.id for key, row in records.items()}
    authorization = {
        'admin': bearer_headers(admin.id),
        'provider': bearer_headers(provider.id),
        'another_provider': bearer_headers(another_provider.id),
    }
    session.commit()
    return ids, authorization


def test_provider_list_and_detail_use_current_assignments(client, session, registry):
    patients, authorization = registry
    provider_headers = authorization['provider']
    listed = client.get(PATIENTS, params={'limit': 1}, headers=provider_headers)
    assert listed.status_code == 200
    assert [patient['id'] for patient in listed.json()] == [str(patients['DEMO-ASSIGNED'])]
    assert client.get(PATIENTS, params={'limit': 1, 'offset': 1}, headers=provider_headers).json() == []
    second = client.get(PATIENTS, headers=authorization['another_provider'])
    assert [patient['id'] for patient in second.json()] == [str(patients['DEMO-OTHER'])]

    allowed_url = f"{PATIENTS}/{patients['DEMO-ASSIGNED']}"
    assert client.get(allowed_url, headers=provider_headers).status_code == 200
    patient_ids = [patients[key] for key in ('DEMO-OTHER', 'DEMO-EXPIRED', 'DEMO-FUTURE')]
    denied = [client.get(f'{PATIENTS}/{identifier}', headers=provider_headers) for identifier in [*patient_ids, uuid4()]]
    assert [response.status_code for response in denied] == [403] * len(denied)
    assert all(response.json() == denied[0].json() for response in denied)

    with Session(session.get_bind()) as independent, independent.begin():
        assignment = independent.scalar(select(ProviderAssignment).where(
            ProviderAssignment.patient_id == patients['DEMO-ASSIGNED'],
        ))
        assignment.revoked_at = NOW
    assert client.get(PATIENTS, headers=provider_headers).json() == []
    assert client.get(allowed_url, headers=provider_headers).status_code == 403


def test_authorized_detail_reads_the_patient_row_once(client, session, registry):
    patients, authorization = registry
    assigned = patients['DEMO-ASSIGNED']
    engine = session.get_bind()
    patient_reads = []

    def record_patient_read(_connection, _cursor, statement, _parameters, _context, _executemany):
        sql = ' '.join(statement.lower().split())
        if sql.startswith('select ') and ' from patient ' in sql:
            patient_reads.append(sql)

    event.listen(engine, 'before_cursor_execute', record_patient_read)
    try:
        response = client.get(f'{PATIENTS}/{assigned}', headers=authorization['provider'])
    finally:
        event.remove(engine, 'before_cursor_execute', record_patient_read)

    assert response.status_code == 200
    assert response.json()['id'] == str(assigned)
    assert len(patient_reads) == 1
    with Session(engine) as independent:
        audit = independent.scalar(select(AuditEvent).where(
            AuditEvent.request_id == UUID(response.headers['X-Request-ID']),
        ))
        assert (audit.action, audit.result) == ('patient.read', 'read')


def test_provider_cannot_update_unassigned_or_identity_fields(client, session, registry):
    patients, authorization = registry
    assigned = patients['DEMO-ASSIGNED']
    other = patients['DEMO-OTHER']
    provider_headers = authorization['provider']
    assigned_url = f'{PATIENTS}/{assigned}'

    updated = client.patch(assigned_url, json={'email': 'updated@example.org'}, headers=provider_headers)
    assert updated.status_code == 200
    assert updated.json()['email'] == 'updated@example.org'
    denied = client.patch(assigned_url, json={'first_name': 'Changed', 'email': None}, headers=provider_headers)
    assert denied.status_code == 403
    cross_patient = client.patch(f'{PATIENTS}/{other}', json={'phone': '555-0100'}, headers=provider_headers)
    assert cross_patient.status_code == 403
    assert client.patch(assigned_url, json={'status': 'inactive'}, headers=provider_headers).status_code == 403
    assert client.delete(assigned_url, headers=provider_headers).status_code == 403
    assert client.post(PATIENTS, headers=provider_headers, json={
        'record_number': 'DEMO-NEW', 'first_name': 'New', 'last_name': 'Patient', 'date_of_birth': '1980-01-01',
    }).status_code == 403

    with Session(session.get_bind()) as independent:
        patient = independent.get(Patient, assigned)
        assert patient.first_name == 'Synthetic'
        assert patient.email == 'updated@example.org'
        assert patient.status == 'active'
        assert patient.inactive_at is None
        assert independent.get(Patient, other).phone is None
        audit = independent.scalar(select(AuditEvent).where(AuditEvent.request_id == UUID(denied.headers['X-Request-ID'])))
        assert (audit.action, audit.result, audit.reason) == ('patient.update', 'denied', 'role_not_allowed')
        cross_patient_audit = independent.scalar(select(AuditEvent).where(
            AuditEvent.request_id == UUID(cross_patient.headers['X-Request-ID']),
        ))
        assert cross_patient_audit.patient_id == other
        assert (cross_patient_audit.action, cross_patient_audit.result, cross_patient_audit.reason) == (
            'patient.update', 'denied', 'no_active_assignment',
        )
