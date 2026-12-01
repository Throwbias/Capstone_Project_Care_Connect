from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.main import app
from app.dose_models import AdherenceAlert
from app.models import AppUser, AuditEvent, Patient, ProviderAssignment, VitalSigns
from app.provider_access import get_decision_clock
from test_care_plan_api import bearer_headers, temporary_coverage


DECISION_TIME = datetime(2026, 6, 10, 4, 58, tzinfo=UTC)


@pytest.fixture
def provider_input_context(monkeypatch, temporary_coverage, bearer_headers):
    monkeypatch.setitem(
        app.dependency_overrides, get_decision_clock, lambda: lambda: DECISION_TIME,
    )
    provider_id, patient_id = temporary_coverage
    return provider_id, patient_id, bearer_headers(provider_id)


def test_assigned_provider_records_audit_ready_heart_rate(client, session, provider_input_context):
    provider_id, patient_id, headers = provider_input_context
    response = client.post(
        f'/api/v1/patients/{patient_id}/vital-signs',
        headers=headers,
        json={'measured_at': '2026-06-09T23:57:00-05:00', 'value': '80.125'},
    )

    assert response.status_code == 201
    body = response.json()
    assert body['kind'] == 'heart_rate'
    assert body['unit'] == 'bpm'
    assert body['value'] == '80.125'
    assert datetime.fromisoformat(body['measured_at']) == datetime(2026, 6, 10, 4, 57, tzinfo=UTC)
    with Session(session.get_bind()) as fresh:
        vital = fresh.scalars(select(VitalSigns)).one()
        assert str(vital.id) == body['id']
        assert vital.patient_id == patient_id
        audit = fresh.scalars(select(AuditEvent)).one()
        assert (audit.actor_id, audit.patient_id, audit.action, audit.result) == (
            provider_id, patient_id, 'vital_sign.create', 'created',
        )
        assert str(audit.request_id) == response.headers['X-Request-ID']


@pytest.mark.parametrize('measured_at,value', [
    ('2026-06-10T04:58:01Z', '80'),
    ('2026-06-10T04:57:00', '80'),
    ('2026-06-10T04:57:00Z', '0'),
    ('2026-06-10T04:57:00Z', '80.0001'),
    ('2026-06-10T04:57:00Z', '1000000000'),
    ('2026-06-10T04:57:00Z', 'NaN'),
])
def test_invalid_heart_rate_is_not_written(client, session, provider_input_context, measured_at, value):
    _, patient_id, headers = provider_input_context
    response = client.post(
        f'/api/v1/patients/{patient_id}/vital-signs',
        headers=headers,
        json={'measured_at': measured_at, 'value': value},
    )
    assert response.status_code == 422
    with Session(session.get_bind()) as fresh:
        assert fresh.scalar(select(VitalSigns)) is None


def test_provider_cannot_record_heart_rate_for_unassigned_patient(client, session, provider_input_context):
    _, _, headers = provider_input_context
    patient = Patient(
        record_number='P002', first_name='Synthetic', last_name='Other', date_of_birth=date(1980, 1, 1),
    )
    session.add(patient)
    session.flush()
    patient_id = patient.id
    session.commit()

    response = client.post(
        f'/api/v1/patients/{patient_id}/vital-signs',
        headers=headers,
        json={'measured_at': '2026-06-10T04:57:00Z', 'value': '80'},
    )
    assert response.status_code == 403
    with Session(session.get_bind()) as fresh:
        assert fresh.scalar(select(VitalSigns)) is None
        denial = fresh.scalars(select(AuditEvent)).one()
        assert (denial.patient_id, denial.result) == (patient_id, 'denied')


def test_alert_acknowledgement_preserves_original_actor_and_time(
    client, session, monkeypatch, provider_input_context, bearer_headers,
):
    provider_id, patient_id, first_headers = provider_input_context
    alert = AdherenceAlert(
        patient_id=patient_id, streak_started_on=date(2026, 6, 1),
        streak_through_on=date(2026, 6, 7), threshold_percent=80,
    )
    second_provider = AppUser(role='provider', is_active=True)
    session.add_all([alert, second_provider])
    session.flush()
    alert_id, second_provider_id = alert.id, second_provider.id
    session.add(ProviderAssignment(
        provider_id=second_provider_id, patient_id=patient_id, starts_at=DECISION_TIME - timedelta(days=1),
    ))
    session.commit()

    url = f'/api/v1/patients/{patient_id}/adherence/alerts/{alert_id}/acknowledgement'
    first = client.put(url, headers=first_headers)
    assert first.status_code == 200
    assert first.json()['acknowledged_by'] == str(provider_id)
    assert datetime.fromisoformat(first.json()['acknowledged_at']) == DECISION_TIME

    monkeypatch.setitem(
        app.dependency_overrides, get_decision_clock, lambda: lambda: DECISION_TIME + timedelta(seconds=1),
    )
    retry = client.put(url, headers=bearer_headers(second_provider_id))
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert retry.headers['X-Request-ID'] != first.headers['X-Request-ID']

    with Session(session.get_bind()) as fresh:
        persisted = fresh.get(AdherenceAlert, alert_id)
        assert (persisted.acknowledged_by, persisted.acknowledged_at) == (provider_id, DECISION_TIME)
        audits = {event.actor_id: event for event in fresh.scalars(select(AuditEvent))}
        assert (audits[provider_id].action, audits[provider_id].result) == (
            'adherence.alert.acknowledge', 'acknowledged',
        )
        assert audits[second_provider_id].result == 'unchanged'


def test_acknowledgement_rejects_alert_id_for_another_patient(client, session, provider_input_context):
    _, patient_id, headers = provider_input_context
    other_patient = Patient(
        record_number='P002', first_name='Synthetic', last_name='Other', date_of_birth=date(1980, 1, 1),
    )
    session.add(other_patient)
    session.flush()
    other_alert = AdherenceAlert(
        patient_id=other_patient.id, streak_started_on=date(2026, 6, 1),
        streak_through_on=date(2026, 6, 7), threshold_percent=80,
    )
    session.add(other_alert)
    session.flush()
    alert_id = other_alert.id
    session.commit()

    response = client.put(
        f'/api/v1/patients/{patient_id}/adherence/alerts/{alert_id}/acknowledgement', headers=headers,
    )

    assert response.status_code == 404
    with Session(session.get_bind()) as fresh:
        assert fresh.get(AdherenceAlert, alert_id).acknowledged_at is None
        event = fresh.scalars(select(AuditEvent)).one()
        assert (event.patient_id, event.result, event.reason) == (
            patient_id, 'denied', 'alert_unavailable',
        )
