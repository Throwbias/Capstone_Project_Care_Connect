from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import authenticated_actor_id
from app.dose_models import AdherenceAlert, MedicationDose
from app.main import app
from app.medications import CHICAGO
from app.models import AppUser, AuditEvent, CarePlan, Medication, Patient, ProviderAssignment
from app.provider_access import get_decision_clock

NOW = datetime(2026, 3, 20, 12, tzinfo=UTC)


def _patient_path(patient_id):
    return f'/api/v1/patients/{patient_id}'


def _schedule(client, patient_id, medication_id, instant):
    return client.post(
        f'{_patient_path(patient_id)}/medications/{medication_id}/doses',
        json={'scheduled_at': instant},
    )


def _log(client, patient_id, dose_id, status):
    return client.put(f'{_patient_path(patient_id)}/doses/{dose_id}/status', json={'status': status})


def _summary(client, patient_id, start, end):
    response = client.get(
        f'{_patient_path(patient_id)}/adherence', params={'start_date': start, 'end_date': end}
    )
    assert response.status_code == 200
    return response.json()


def _seed_dose(session, medication_id, scheduled_at, status=None):
    dose = MedicationDose(
        medication_id=medication_id, scheduled_at=scheduled_at, status=status,
        recorded_at=scheduled_at if status else None,
    )
    session.add(dose)
    session.flush()
    return dose.id


def _local_dose(day, hour=7):
    return datetime.combine(day, time(hour), CHICAGO).astimezone(UTC)


@pytest.fixture
def assigned_medications(session, monkeypatch):
    provider = AppUser(role='provider', is_active=True)
    patients = [
        Patient(
            record_number=f'MED-{number}', first_name='Synthetic', last_name='Person',
            date_of_birth=date(1980, 1, 1),
        )
        for number in range(2)
    ]
    session.add_all([provider, *patients])
    session.flush()
    patient_ids = [patient.id for patient in patients]
    provider_id = provider.id
    plans = [
        CarePlan(patient_id=patient_id, title='Fictional regimen', starts_on=date(2026, 3, 1))
        for patient_id in patient_ids
    ]
    session.add_all([
        *plans,
        *(ProviderAssignment(
            provider_id=provider_id, patient_id=patient_id, starts_at=NOW - timedelta(days=30)
        ) for patient_id in patient_ids),
    ])
    session.flush()
    medications = [
        Medication(
            patient_id=plan.patient_id, care_plan_id=plan.id, name='Fictional medication',
            dose_amount=1, dose_unit='unit', route='oral', frequency='recorded explicitly',
            starts_on=date(2026, 3, 1),
        )
        for plan in plans
    ]
    session.add_all(medications)
    session.flush()
    identifiers = tuple(zip(patient_ids, (medication.id for medication in medications)))
    session.commit()
    clock = [NOW]
    monkeypatch.delenv('CARECONNECT_ADHERENCE_THRESHOLD', raising=False)
    monkeypatch.setitem(app.dependency_overrides, authenticated_actor_id, lambda: provider_id)
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: clock[0])
    return identifiers, clock


def test_schedule_dose_normalizes_time_checks_ownership_and_audits(
    client, session, assigned_medications,
):
    ((patient_id, medication_id), (_, other_medication_id)), _ = assigned_medications
    assert _schedule(client, patient_id, medication_id, '2026-03-20T08:00:00').status_code == 422
    denied = _schedule(client, patient_id, other_medication_id, '2026-03-20T08:00:00-05:00')
    assert denied.status_code == 404

    created = _schedule(client, patient_id, medication_id, '2026-03-20T08:00:00-05:00')
    assert created.status_code == 201
    assert created.json()['scheduled_at'] == '2026-03-20T13:00:00Z'
    assert created.json()['status'] is None
    duplicate = _schedule(client, patient_id, medication_id, '2026-03-20T13:00:00Z')
    assert duplicate.status_code == 409

    with Session(session.get_bind()) as persisted:
        assert persisted.scalars(select(MedicationDose)).one().medication_id == medication_id
        audits = {str(audit.request_id): audit for audit in persisted.scalars(select(AuditEvent))}
        assert audits[created.headers['X-Request-ID']].result == 'created'
        assert audits[denied.headers['X-Request-ID']].reason == 'medication_unavailable'


def test_one_status_per_due_dose_with_idempotent_retry(client, session, assigned_medications):
    ((patient_id, medication_id), (_, other_medication_id)), _ = assigned_medications
    dose_id = _seed_dose(session, medication_id, NOW)
    future_id = _seed_dose(session, medication_id, NOW + timedelta(seconds=1))
    other_id = _seed_dose(session, other_medication_id, NOW)
    session.commit()

    assert _log(client, patient_id, future_id, 'taken').status_code == 409
    assert _log(client, patient_id, other_id, 'taken').status_code == 404
    saved = _log(client, patient_id, dose_id, 'delayed')
    retried = _log(client, patient_id, dose_id, 'delayed')
    assert saved.status_code == retried.status_code == 200
    assert saved.json() == retried.json()
    assert saved.json()['status'] == 'delayed'
    assert _log(client, patient_id, dose_id, 'missed').status_code == 409

    with Session(session.get_bind()) as persisted:
        dose = persisted.get(MedicationDose, dose_id)
        assert (dose.status, dose.recorded_at) == ('delayed', NOW)
        retry_audit = persisted.scalar(select(AuditEvent).where(
            AuditEvent.request_id == UUID(retried.headers['X-Request-ID'])
        ))
        assert retry_audit.result == 'unchanged'


def test_dose_history_uses_inclusive_chicago_dates_across_dst(client, session, assigned_medications):
    ((patient_id, medication_id), (_, other_medication_id)), _ = assigned_medications
    day = date(2026, 3, 8)
    start = _local_dose(day, hour=0)
    end = _local_dose(day + timedelta(days=1), hour=0)
    assert end - start == timedelta(hours=23)
    _seed_dose(session, medication_id, start - timedelta(seconds=1))
    first_id = _seed_dose(session, medication_id, start)
    second_id = _seed_dose(session, medication_id, end - timedelta(seconds=1))
    _seed_dose(session, medication_id, end)
    _seed_dose(session, other_medication_id, start)
    session.commit()

    path = f'{_patient_path(patient_id)}/doses'
    response = client.get(path, params={'start_date': day, 'end_date': day})
    assert response.status_code == 200
    assert [row['id'] for row in response.json()] == [str(first_id), str(second_id)]
    paginated = client.get(path, params={'start_date': day, 'end_date': day, 'limit': 1, 'offset': 1})
    assert [row['id'] for row in paginated.json()] == [str(second_id)]
    assert client.get(path, params={'start_date': day + timedelta(days=1), 'end_date': day}).status_code == 422


def test_adherence_counts_all_due_doses_and_reports_no_score_when_empty(
    client, session, monkeypatch, assigned_medications,
):
    ((patient_id, medication_id), (_, other_medication_id)), _ = assigned_medications
    for offset, status in enumerate(['taken', 'delayed', 'missed', None]):
        _seed_dose(session, medication_id, NOW - timedelta(minutes=offset), status)
    _seed_dose(session, medication_id, NOW + timedelta(seconds=1))
    _seed_dose(session, other_medication_id, NOW, 'taken')
    session.commit()
    monkeypatch.setenv('CARECONNECT_ADHERENCE_THRESHOLD', '65')

    result = _summary(client, patient_id, '2026-03-20', '2026-03-20')
    assert (result['scheduled_count'], result['counted_count'], result['score_percent']) == (4, 2, 50)
    assert result['threshold_percent'] == 65
    empty = _summary(client, patient_id, '2026-03-21', '2026-03-21')
    assert (empty['scheduled_count'], empty['counted_count'], empty['score_percent']) == (0, 0, None)


def test_completed_days_trigger_one_alert_from_log_and_evaluation(
    client, session, assigned_medications,
):
    ((patient_id, medication_id), _), clock = assigned_medications
    first_day = date(2026, 3, 14)
    for offset in range(6):
        _seed_dose(session, medication_id, _local_dose(first_day + timedelta(days=offset)))
    last_id = _seed_dose(session, medication_id, _local_dose(date(2026, 3, 20), hour=0))
    session.commit()
    path = f'{_patient_path(patient_id)}/adherence/evaluations'

    assert client.post(path).status_code == 202
    assert _summary(client, patient_id, '2026-03-14', '2026-03-20')['alerts'] == []

    clock[0] += timedelta(days=1)
    assert _log(client, patient_id, last_id, 'missed').status_code == 200
    first = _summary(client, patient_id, '2026-03-14', '2026-03-20')['alerts']
    assert len(first) == 1
    assert (first[0]['streak_started_on'], first[0]['streak_through_on']) == ('2026-03-14', '2026-03-20')
    assert first[0]['threshold_percent'] == 80
    assert _log(client, patient_id, last_id, 'missed').status_code == 200
    assert client.post(path).status_code == 202
    assert _summary(client, patient_id, '2026-03-14', '2026-03-20')['alerts'] == first

    _seed_dose(session, medication_id, _local_dose(date(2026, 3, 21)))
    session.commit()
    clock[0] += timedelta(days=1)
    assert client.post(path).status_code == 202
    with Session(session.get_bind()) as persisted:
        alert = persisted.scalars(select(AdherenceAlert)).one()
        assert str(alert.id) == first[0]['id']
        assert alert.streak_through_on == date(2026, 3, 21)


@pytest.mark.parametrize('taken_count', [None, 4, 5], ids=['no-doses', 'at-threshold', 'above-threshold'])
def test_no_score_at_threshold_or_above_breaks_seven_day_streak(
    client, session, assigned_medications, taken_count,
):
    ((patient_id, medication_id), _), _ = assigned_medications
    first_day = date(2026, 3, 10)
    for offset in range(7):
        day = first_day + timedelta(days=offset)
        if offset != 3:
            _seed_dose(session, medication_id, _local_dose(day))
        elif taken_count is not None:
            for hour in range(5):
                status = 'taken' if hour < taken_count else 'missed'
                _seed_dose(session, medication_id, _local_dose(day, hour=hour), status)
    session.commit()

    assert client.post(f'{_patient_path(patient_id)}/adherence/evaluations').status_code == 202
    assert _summary(client, patient_id, '2026-03-10', '2026-03-16')['alerts'] == []
