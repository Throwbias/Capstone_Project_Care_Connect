from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.dose_models import AdherenceAlert, MedicationDose
from app.main import app
from app.models import AppUser, CarePlan, Medication, Patient, ProviderAssignment, VitalSigns
from app.provider_access import get_decision_clock
from app.risk_models import CohortReadAudit
from test_care_plan_api import bearer_headers

COHORT_URL = '/api/v1/providers/cohort-risk'
AS_OF = datetime(2026, 6, 10, 17, tzinfo=UTC)
PRIOR = datetime(2026, 6, 1, 17, tzinfo=UTC)
RECENT = datetime(2026, 6, 8, 17, tzinfo=UTC)


@pytest.fixture
def risk_clock(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_decision_clock, lambda: lambda: AS_OF)
    monkeypatch.setenv('CARECONNECT_ADHERENCE_THRESHOLD', '80')
    monkeypatch.setenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', '20')


def seed_patient(session, actor, key, *, current=None, counted=4, assigned=True):
    patient = Patient(record_number=key, first_name='Synthetic', last_name=key, date_of_birth=date(1980, 1, 1))
    session.add(patient)
    session.flush()
    if assigned:
        session.add(ProviderAssignment(
            provider_id=actor.id, patient_id=patient.id, starts_at=AS_OF - timedelta(days=30),
        ))

    session.add(VitalSigns(patient_id=patient.id, kind='heart_rate', value=Decimal(70), unit='bpm', measured_at=PRIOR))
    if current is not None:
        session.add(VitalSigns(patient_id=patient.id, kind='heart_rate', value=Decimal(current), unit='bpm', measured_at=RECENT))
    plan = CarePlan(patient_id=patient.id, title='Synthetic draft', starts_on=PRIOR.date())
    session.add(plan)
    session.flush()
    medication = Medication(
        patient_id=patient.id, care_plan_id=plan.id, name='Synthetic', dose_amount=Decimal(1),
        dose_unit='unit', route='demo', frequency='scheduled', starts_on=PRIOR.date(),
    )
    session.add(medication)
    session.flush()
    for index in range(5):
        due = RECENT - timedelta(days=index)
        status = 'taken' if index < counted else None
        session.add(MedicationDose(
            medication_id=medication.id, scheduled_at=due, status=status,
            recorded_at=due if status else None,
        ))
    return patient


def test_cohort_scores_tiers_and_keeps_scope(client, session, risk_clock, bearer_headers):
    actor = AppUser(role='provider', is_active=True)
    session.add(actor)
    session.flush()
    actor_id = actor.id
    seed_patient(session, actor, 'DEMO-LOW', current=70)
    seed_patient(session, actor, 'DEMO-MOD', current=84)
    high = seed_patient(session, actor, 'DEMO-HIGH', current=84, counted=3)
    seed_patient(session, actor, 'DEMO-INSUFF', counted=3)
    seed_patient(session, actor, 'DEMO-OTHER', current=105, counted=0, assigned=False)
    session.add_all([
        AdherenceAlert(patient_id=high.id, streak_started_on=date(2026, 5, 20), streak_through_on=date(2026, 5, 26), threshold_percent=80, acknowledged_at=RECENT, acknowledged_by=actor_id),
        AdherenceAlert(patient_id=high.id, streak_started_on=date(2026, 6, 3), streak_through_on=date(2026, 6, 9), threshold_percent=80),
        VitalSigns(patient_id=high.id, kind='heart_rate', value=Decimal(300), unit='bpm', measured_at=AS_OF + timedelta(seconds=1)),
    ])
    session.commit()

    response = client.get(COHORT_URL, headers=bearer_headers(actor_id))

    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot['counts'] == {'low': 1, 'moderate': 1, 'high': 1, 'insufficient_data': 1}
    assert snapshot['recent_window'] == {'start_date': '2026-06-04', 'end_date': '2026-06-10'}
    patients = {person['record_number']: person for person in snapshot['patients']}
    assert 'DEMO-OTHER' not in patients
    assert patients['DEMO-LOW']['adherence_percent'] == 80.0
    assert patients['DEMO-MOD']['heart_rate_change_percent'] == 20.0
    assert patients['DEMO-MOD']['score'] == 1
    assert patients['DEMO-HIGH']['adherence_flag'] is True
    assert (patients['DEMO-HIGH']['scheduled_doses'], patients['DEMO-HIGH']['counted_doses']) == (5, 3)
    assert patients['DEMO-HIGH']['score'] == 2
    assert len(patients['DEMO-HIGH']['open_alerts']) == 1
    assert patients['DEMO-INSUFF']['score'] is None
    assert patients['DEMO-INSUFF']['heart_rate_flag'] is None
    with Session(session.get_bind()) as fresh:
        audit = fresh.scalars(select(CohortReadAudit)).one()
        assert audit.actor_id == actor_id
        assert audit.result == 'read'
        assert str(audit.request_id) == response.headers['X-Request-ID']


def test_configured_threshold_and_revocation_take_effect_on_next_read(
    client, session, risk_clock, monkeypatch, bearer_headers,
):
    actor = AppUser(role='provider', is_active=True)
    session.add(actor)
    session.flush()
    actor_id = actor.id
    seed_patient(session, actor, 'DEMO-REVOKED', current=84)
    session.commit()
    headers = bearer_headers(actor_id)
    assert client.get(COHORT_URL, headers=headers).json()['counts']['moderate'] == 1
    monkeypatch.setenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', '21')
    assert client.get(COHORT_URL, headers=headers).json()['counts']['low'] == 1
    with Session(session.get_bind()) as fresh, fresh.begin():
        fresh.scalars(select(ProviderAssignment)).one().revoked_at = AS_OF
    response = client.get(COHORT_URL, headers=headers)
    assert response.status_code == 200
    assert response.json()['patients'] == []


def test_cohort_endpoint_rejects_missing_token_and_wrong_role(client, session, bearer_headers):
    assert client.get(COHORT_URL).status_code == 401
    actor = AppUser(role='patient', is_active=True)
    session.add(actor)
    session.flush()
    actor_id = actor.id
    session.commit()
    assert client.get(COHORT_URL, headers=bearer_headers(actor_id)).status_code == 403


def test_exact_vital_threshold_with_repeating_means(client, session, risk_clock, bearer_headers):
    actor = AppUser(role='provider', is_active=True)
    session.add(actor)
    session.flush()
    actor_id = actor.id
    patient = seed_patient(session, actor, 'DEMO-EXACT', current='81.2')
    for value in (65, 68):
        session.add(VitalSigns(
            patient_id=patient.id, kind='heart_rate', unit='bpm', value=Decimal(value), measured_at=PRIOR,
        ))
    session.commit()

    response = client.get(COHORT_URL, headers=bearer_headers(actor_id))

    assert response.status_code == 200
    risk = response.json()['patients'][0]
    assert risk['heart_rate_change_percent'] == 20.0
    assert risk['heart_rate_flag'] is True
    assert risk['tier'] == 'moderate'
