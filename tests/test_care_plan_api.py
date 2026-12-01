from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session


PLAN_DATA = {'title': 'Synthetic plan', 'starts_on': '2026-06-10'}
COVERAGE_END = datetime(2026, 6, 10, 5, tzinfo=UTC)


def care_plan_url(patient_id):
    return f'/api/v1/patients/{patient_id}/care-plans'


@pytest.fixture
def temporary_coverage(session):
    from app.models import AppUser, Patient, ProviderAssignment

    provider = AppUser(role='provider', is_active=True)
    patient = Patient(
        record_number='P001',
        first_name='Test',
        last_name='Person',
        date_of_birth=date(1980, 1, 1),
    )
    session.add_all([provider, patient])
    session.flush()
    provider_id, patient_id = provider.id, patient.id
    session.add(ProviderAssignment(
        provider_id=provider_id,
        patient_id=patient_id,
        starts_at=COVERAGE_END - timedelta(days=1),
        ends_at=COVERAGE_END,
    ))
    session.commit()
    return provider_id, patient_id


@pytest.fixture
def bearer_headers(monkeypatch):
    import jwt

    secret = 'careconnect-test-signing-key-valid-only-for-tests'
    issuer = 'https://identity.example.test'
    audience = 'careconnect-test-api'
    monkeypatch.setenv('CARECONNECT_JWT_SECRET', secret)
    monkeypatch.setenv('CARECONNECT_JWT_ISSUER', issuer)
    monkeypatch.setenv('CARECONNECT_JWT_AUDIENCE', audience)

    def make_headers(provider_id, token_audience=audience):
        token = jwt.encode(
            {
                'sub': str(provider_id),
                'iss': issuer,
                'aud': token_audience,
                'exp': datetime.now(UTC) + timedelta(hours=1),
            },
            secret,
            algorithm='HS256',
        )
        return {'Authorization': f'Bearer {token}'}

    return make_headers


def test_care_plan_creation_requires_authentication(client):
    response = client.post(care_plan_url(uuid4()), json=PLAN_DATA)

    assert response.status_code == 401


@pytest.mark.parametrize(
    ('decision_time', 'status_code', 'result', 'reason'),
    [
        pytest.param(
            COVERAGE_END - timedelta(seconds=1), 201, 'created', None, id='before-cutoff',
        ),
        pytest.param(
            COVERAGE_END, 403, 'denied', 'no_active_assignment', id='at-cutoff',
        ),
    ],
)
def test_temporary_coverage_cutoff(
    client, session, monkeypatch, temporary_coverage, bearer_headers,
    decision_time, status_code, result, reason,
):
    from app.care_plans import get_decision_clock
    from app.main import app
    from app.models import AuditEvent, CarePlan

    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: decision_time)
    provider_id, patient_id = temporary_coverage

    response = client.post(
        care_plan_url(patient_id), json=PLAN_DATA, headers=bearer_headers(provider_id),
    )

    assert response.status_code == status_code
    with Session(session.get_bind()) as fresh_session:
        audit = fresh_session.scalars(select(AuditEvent)).one()
        assert audit.actor_id == provider_id
        assert audit.patient_id == patient_id
        assert audit.action == 'care_plan.create'
        assert audit.result == result
        assert audit.reason == reason
        assert audit.created_at == decision_time
        assert str(audit.request_id) == response.headers['X-Request-ID']

        plans = fresh_session.scalars(select(CarePlan)).all()
        if status_code == 201:
            assert len(plans) == 1
            assert plans[0].patient_id == patient_id
            assert plans[0].title == PLAN_DATA['title']
            assert plans[0].status == 'draft'
            assert response.json()['id'] == str(plans[0].id)
            assert response.json()['status'] == 'draft'
        else:
            assert plans == []


def test_care_plan_creation_rejects_token_for_another_audience(
    client, session, temporary_coverage, bearer_headers,
):
    from app.models import AuditEvent, CarePlan

    provider_id, patient_id = temporary_coverage
    response = client.post(
        care_plan_url(patient_id),
        json=PLAN_DATA,
        headers=bearer_headers(provider_id, token_audience='other-api'),
    )

    assert response.status_code == 401
    with Session(session.get_bind()) as fresh_session:
        assert fresh_session.scalars(select(CarePlan)).all() == []
        assert fresh_session.scalars(select(AuditEvent)).all() == []


def test_care_plan_creation_rolls_back_when_audit_write_fails(
    client, session, monkeypatch, temporary_coverage, bearer_headers,
):
    from app.care_plans import get_decision_clock
    from app.main import app
    from app.models import AuditEvent, CarePlan

    decision_time = COVERAGE_END - timedelta(seconds=1)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: decision_time)
    with session.get_bind().begin() as connection:
        connection.exec_driver_sql(
            f'CREATE TRIGGER reject_audit BEFORE INSERT ON {AuditEvent.__tablename__} '
            "BEGIN SELECT RAISE(ABORT, 'injected audit write failure'); END"
        )
    provider_id, patient_id = temporary_coverage

    response = client.post(
        care_plan_url(patient_id), json=PLAN_DATA, headers=bearer_headers(provider_id),
    )

    assert response.status_code == 500
    assert 'injected audit write failure' not in response.text
    with Session(session.get_bind()) as fresh_session:
        assert fresh_session.scalars(select(CarePlan)).all() == []
        assert fresh_session.scalars(select(AuditEvent)).all() == []


def test_ongoing_assignment_stops_granting_access_when_revoked(
    client, session, monkeypatch, temporary_coverage, bearer_headers,
):
    from app.care_plans import get_decision_clock
    from app.main import app
    from app.models import AuditEvent, CarePlan, ProviderAssignment

    decision_time = COVERAGE_END + timedelta(days=1)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: decision_time)
    assignment = session.scalars(select(ProviderAssignment)).one()
    assignment.ends_at = None
    session.commit()
    provider_id, patient_id = temporary_coverage
    headers = bearer_headers(provider_id)

    allowed = client.post(care_plan_url(patient_id), json=PLAN_DATA, headers=headers)
    assert allowed.status_code == 201

    with Session(session.get_bind()) as revocation_session:
        assignment = revocation_session.scalars(select(ProviderAssignment)).one()
        assignment.revoked_at = decision_time
        revocation_session.commit()

    denied = client.post(care_plan_url(patient_id), json=PLAN_DATA, headers=headers)
    assert denied.status_code == 403
    assert denied.json() == {'detail': 'Care plan creation is not permitted'}
    with Session(session.get_bind()) as fresh_session:
        plan = fresh_session.scalars(select(CarePlan)).one()
        assert str(plan.id) == allowed.json()['id']
        assert {
            audit.result: audit.reason for audit in fresh_session.scalars(select(AuditEvent))
        } == {'created': None, 'denied': 'no_active_assignment'}


def test_valid_provider_token_does_not_grant_access_to_other_patients(
    client, session, monkeypatch, temporary_coverage, bearer_headers,
):
    from app.care_plans import get_decision_clock
    from app.main import app
    from app.models import AppUser, AuditEvent, CarePlan, Patient, ProviderAssignment

    decision_time = COVERAGE_END - timedelta(seconds=1)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: decision_time)
    other_provider = AppUser(role='provider', is_active=True)
    other_patient = Patient(
        record_number='P002', first_name='Other', last_name='Person',
        date_of_birth=date(1980, 1, 1),
    )
    session.add_all([other_provider, other_patient])
    session.flush()
    other_patient_id = other_patient.id
    session.add(ProviderAssignment(
        provider_id=other_provider.id,
        patient_id=other_patient_id,
        starts_at=decision_time - timedelta(days=1),
    ))
    session.commit()
    provider_id, _ = temporary_coverage
    inaccessible_patients = (other_patient_id, uuid4())
    headers = bearer_headers(provider_id)

    for patient_id in inaccessible_patients:
        response = client.post(care_plan_url(patient_id), json=PLAN_DATA, headers=headers)
        assert response.status_code == 403
        assert response.json() == {'detail': 'Care plan creation is not permitted'}

    with Session(session.get_bind()) as fresh_session:
        assert fresh_session.scalars(select(CarePlan)).all() == []
        assert {
            (audit.actor_id, audit.patient_id, audit.result, audit.reason)
            for audit in fresh_session.scalars(select(AuditEvent))
        } == {
            (provider_id, patient_id, 'denied', 'no_active_assignment')
            for patient_id in inaccessible_patients
        }
