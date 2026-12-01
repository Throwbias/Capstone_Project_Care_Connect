from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import authenticated_actor_id
from app.care_plans import get_decision_clock
from app.main import app
from app.models import AppUser, AuditEvent, CarePlan, Patient, ProviderAssignment


def _plans_url(patient_id):
    return f'/api/v1/patients/{patient_id}/care-plans'


@pytest.fixture
def assigned_plans(session, monkeypatch):
    now = datetime(2026, 6, 10, 5, tzinfo=UTC)
    provider = AppUser(role='provider', is_active=True)
    patient = Patient(
        record_number='P001', first_name='Synthetic', last_name='Patient',
        date_of_birth=date(1980, 1, 1),
    )
    other_patient = Patient(
        record_number='P002', first_name='Other', last_name='Patient',
        date_of_birth=date(1980, 1, 1),
    )
    session.add_all([provider, patient, other_patient])
    session.flush()
    assignment = ProviderAssignment(
        provider_id=provider.id, patient_id=patient.id, starts_at=now - timedelta(days=1)
    )
    plans = [
        CarePlan(patient_id=patient.id, title=f'Plan {number}', starts_on=now.date(), created_at=now)
        for number in range(2)
    ]
    other_plan = CarePlan(
        patient_id=other_patient.id, title='Other plan', starts_on=now.date(),
        created_at=now - timedelta(days=1),
    )
    session.add_all([assignment, other_plan, *plans])
    session.flush()
    provider_id = provider.id
    patient_id = patient.id
    assignment_id = assignment.id
    other_plan_id = other_plan.id
    plan_ids = sorted(plan.id for plan in plans)
    session.commit()
    monkeypatch.setitem(app.dependency_overrides, authenticated_actor_id, lambda: provider_id)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: now)
    return provider_id, patient_id, assignment_id, plan_ids, other_plan_id


def _audit_for_response(session, response):
    with Session(session.get_bind()) as fresh_session:
        return fresh_session.scalars(
            select(AuditEvent).where(AuditEvent.request_id == UUID(response.headers['X-Request-ID']))
        ).one()


@pytest.mark.parametrize('detail', [False, True], ids=['list', 'detail'])
def test_care_plan_reads_require_authentication(client, detail):
    url = _plans_url(uuid4())
    if detail:
        url = f'{url}/{uuid4()}'
    response = client.get(url)

    assert response.status_code == 401


def test_list_care_plans_scopes_and_paginates_before_auditing(client, session, assigned_plans):
    provider_id, patient_id, _, plan_ids, _ = assigned_plans
    response = client.get(_plans_url(patient_id), params={'limit': 1, 'offset': 1})

    assert response.status_code == 200
    assert [plan['id'] for plan in response.json()] == [str(plan_ids[1])]
    assert response.json()[0]['patient_id'] == str(patient_id)
    assert response.headers['Cache-Control'] == 'no-store'
    audit = _audit_for_response(session, response)
    assert (audit.actor_id, audit.patient_id, audit.action, audit.result, audit.reason) == (
        provider_id, patient_id, 'care_plan.list', 'read', None,
    )
    assert client.get(_plans_url(patient_id), params={'limit': 101}).status_code == 422


def test_read_care_plan_scopes_the_plan_id_and_records_the_result(client, session, assigned_plans):
    provider_id, patient_id, _, plan_ids, other_plan_id = assigned_plans
    url = _plans_url(patient_id)
    response = client.get(f'{url}/{plan_ids[0]}')

    assert response.status_code == 200
    assert response.json()['id'] == str(plan_ids[0])
    assert response.json()['patient_id'] == str(patient_id)
    audit = _audit_for_response(session, response)
    assert (audit.actor_id, audit.patient_id, audit.action, audit.result, audit.reason) == (
        provider_id, patient_id, 'care_plan.read', 'read', None,
    )

    outside_scope = client.get(f'{url}/{other_plan_id}')
    missing_plan = client.get(f'{url}/{uuid4()}')
    assert outside_scope.status_code == missing_plan.status_code == 404
    assert outside_scope.json() == missing_plan.json() == {'detail': 'Care plan not found'}
    audit = _audit_for_response(session, outside_scope)
    assert (audit.action, audit.result, audit.reason) == (
        'care_plan.read', 'denied', 'plan_unavailable',
    )


def test_revoked_assignment_denies_list_and_detail(client, session, assigned_plans):
    provider_id, patient_id, assignment_id, plan_ids, _ = assigned_plans
    assignment = session.get(ProviderAssignment, assignment_id)
    assignment.revoked_at = datetime(2026, 6, 10, 5, tzinfo=UTC)
    session.commit()
    url = _plans_url(patient_id)

    for route, action in ((url, 'care_plan.list'), (f'{url}/{plan_ids[0]}', 'care_plan.read')):
        response = client.get(route)
        assert response.status_code == 403
        assert response.json() == {'detail': 'Care plan access is not permitted'}
        audit = _audit_for_response(session, response)
        assert (audit.actor_id, audit.patient_id, audit.action, audit.result, audit.reason) == (
            provider_id, patient_id, action, 'denied', 'no_active_assignment',
        )


def test_assigned_but_deleted_patient_returns_not_found(client, session, assigned_plans):
    _, patient_id, _, plan_ids, _ = assigned_plans
    patient = session.get(Patient, patient_id)
    patient.status = 'inactive'
    patient.inactive_at = datetime(2026, 6, 10, 5, tzinfo=UTC)
    session.commit()

    response = client.get(f'{_plans_url(patient_id)}/{plan_ids[0]}')

    assert response.status_code == 404
    assert response.json() == {'detail': 'Patient not found'}
    assert _audit_for_response(session, response).reason == 'patient_unavailable'


def test_care_plan_read_audit_failure_withholds_plan_data(client, session, assigned_plans):
    _, patient_id, _, plan_ids, _ = assigned_plans
    with session.get_bind().begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_read_audit BEFORE INSERT ON audit_event "
            "BEGIN SELECT RAISE(ABORT, 'injected audit write failure'); END"
        )

    response = client.get(f'{_plans_url(patient_id)}/{plan_ids[0]}')

    assert response.status_code == 500
    assert response.json() == {'detail': 'Care plan access could not be completed'}
