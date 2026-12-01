import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from os import getenv
from statistics import mean
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .dose_models import AdherenceAlert, MedicationDose
from .medications import AlertRead, CHICAGO, COUNTED_STATUSES, adherence_threshold
from .models import AppUser, Medication, Patient, ProviderAssignment, VitalSigns
from .provider_access import get_decision_clock
from .risk_models import CohortReadAudit

router = APIRouter(prefix='/api/v1/providers', tags=['Provider risk'])
logger = logging.getLogger(__name__)

RiskTier = Literal['low', 'moderate', 'high', 'insufficient_data']
TIERS = ('low', 'moderate', 'high', 'insufficient_data')
LOOKBACK_DAYS = 7


class RiskRules(BaseModel):
    heart_rate_change_threshold: float
    adherence_threshold: int
    lookback_days: int = LOOKBACK_DAYS


class DateWindow(BaseModel):
    start_date: date
    end_date: date


class PatientRisk(BaseModel):
    patient_id: UUID
    record_number: str
    first_name: str
    last_name: str
    tier: RiskTier
    score: int | None
    current_heart_rate_mean: float | None
    previous_heart_rate_mean: float | None
    heart_rate_change_percent: float | None
    adherence_percent: float | None
    counted_doses: int
    scheduled_doses: int
    heart_rate_flag: bool | None
    adherence_flag: bool | None
    open_alerts: list[AlertRead]


class CohortRisk(BaseModel):
    as_of: datetime
    rules: RiskRules
    recent_window: DateWindow
    comparison_window: DateWindow
    counts: dict[RiskTier, int]
    patients: list[PatientRisk]


def vital_change_threshold() -> Decimal:
    try:
        threshold = Decimal(getenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', '20'))
    except InvalidOperation:
        raise HTTPException(503, 'Risk scoring configuration is unavailable') from None
    if not threshold.is_finite() or not 0 < threshold <= 10000:
        raise HTTPException(503, 'Risk scoring configuration is unavailable')
    return threshold


def _midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, CHICAGO).astimezone(UTC)


def _display_value(value: Decimal | Fraction | None) -> float | None:
    return float(round(value, 2)) if value is not None else None


def _patient_risk(
    patient: Patient,
    current: list[Decimal],
    previous: list[Decimal],
    counts: tuple[int, int],
    alerts: list[AlertRead],
    change_threshold: Decimal,
    dose_threshold: int,
) -> PatientRisk:
    current_mean = mean(map(Fraction, current)) if current else None
    previous_mean = mean(map(Fraction, previous)) if previous else None
    change = (
        abs(current_mean - previous_mean) * 100 / previous_mean
        if current_mean is not None and previous_mean is not None and previous_mean > 0 else None
    )
    scheduled, counted = counts
    dose_percent = Decimal(counted * 100) / scheduled if scheduled else None
    heart_flag = change >= Fraction(change_threshold) if change is not None else None
    dose_flag = counted * 100 < scheduled * dose_threshold if scheduled else None
    score = int(heart_flag) + int(dose_flag) if heart_flag is not None and dose_flag is not None else None
    tier = TIERS[score] if score is not None else 'insufficient_data'

    return PatientRisk(
        patient_id=patient.id,
        record_number=patient.record_number,
        first_name=patient.first_name,
        last_name=patient.last_name,
        tier=tier,
        score=score,
        current_heart_rate_mean=_display_value(current_mean),
        previous_heart_rate_mean=_display_value(previous_mean),
        heart_rate_change_percent=_display_value(change),
        adherence_percent=_display_value(dose_percent),
        counted_doses=counted,
        scheduled_doses=scheduled,
        heart_rate_flag=heart_flag,
        adherence_flag=dose_flag,
        open_alerts=alerts,
    )


def _build_snapshot(
    session: Session,
    assignments: list[ProviderAssignment],
    as_of: datetime,
    change_threshold: Decimal,
    dose_threshold: int,
) -> CohortRisk:
    today = as_of.astimezone(CHICAGO).date()
    recent_start = today - timedelta(days=LOOKBACK_DAYS - 1)
    previous_start = recent_start - timedelta(days=LOOKBACK_DAYS)
    recent_utc = _midnight_utc(recent_start)
    previous_utc = _midnight_utc(previous_start)
    eligible_ids = {
        assignment.patient_id for assignment in assignments
        if assignment.starts_at <= as_of and (assignment.ends_at is None or as_of < assignment.ends_at)
    }
    counts = dict.fromkeys(TIERS, 0)
    snapshot = CohortRisk(
        as_of=as_of,
        rules=RiskRules(heart_rate_change_threshold=float(change_threshold), adherence_threshold=dose_threshold),
        recent_window=DateWindow(start_date=recent_start, end_date=today),
        comparison_window=DateWindow(start_date=previous_start, end_date=recent_start - timedelta(days=1)),
        counts=counts,
        patients=[],
    )
    if not eligible_ids:
        return snapshot

    patients = session.scalars(
        select(Patient)
        .where(Patient.id.in_(eligible_ids), Patient.inactive_at.is_(None))
        .order_by(Patient.id)
        .with_for_update()
    ).all()
    if not patients:
        return snapshot

    patient_ids = [patient.id for patient in patients]
    current: dict[UUID, list[Decimal]] = defaultdict(list)
    previous: dict[UUID, list[Decimal]] = defaultdict(list)
    for patient_id, measured_at, value in session.execute(
        select(VitalSigns.patient_id, VitalSigns.measured_at, VitalSigns.value).where(
            VitalSigns.patient_id.in_(patient_ids),
            VitalSigns.kind == 'heart_rate',
            VitalSigns.measured_at >= previous_utc,
            VitalSigns.measured_at <= as_of,
        )
    ):
        if measured_at >= recent_utc:
            current[patient_id].append(value)
        else:
            previous[patient_id].append(value)

    doses = {
        patient_id: (scheduled, counted)
        for patient_id, scheduled, counted in session.execute(
            select(
                Medication.patient_id,
                func.count(MedicationDose.id),
                func.sum(case((MedicationDose.status.in_(sorted(COUNTED_STATUSES)), 1), else_=0)),
            )
            .join(MedicationDose, MedicationDose.medication_id == Medication.id)
            .where(
                Medication.patient_id.in_(patient_ids),
                MedicationDose.scheduled_at >= recent_utc,
                MedicationDose.scheduled_at <= as_of,
            )
            .group_by(Medication.patient_id)
        )
    }
    open_alerts: dict[UUID, list[AlertRead]] = defaultdict(list)
    for alert in session.scalars(
        select(AdherenceAlert)
        .where(AdherenceAlert.patient_id.in_(patient_ids), AdherenceAlert.acknowledged_at.is_(None))
        .order_by(AdherenceAlert.created_at.desc(), AdherenceAlert.id)
    ):
        open_alerts[alert.patient_id].append(AlertRead.model_validate(alert))

    for patient in sorted(patients, key=lambda person: (person.record_number, person.id)):
        risk = _patient_risk(
            patient, current[patient.id], previous[patient.id],
            doses.get(patient.id, (0, 0)), open_alerts[patient.id], change_threshold, dose_threshold,
        )
        snapshot.patients.append(risk)
        snapshot.counts[risk.tier] += 1
    return snapshot


@router.get('/cohort-risk', response_model=CohortRisk)
def read_cohort_risk(
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
    change_threshold: Annotated[Decimal, Depends(vital_change_threshold)],
    dose_threshold: Annotated[int, Depends(adherence_threshold)],
):
    request_id = uuid4()
    trace = {'X-Request-ID': str(request_id)}
    response.headers.update(trace)
    try:
        if session.get_bind().dialect.name == 'sqlite':
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        actor = session.scalar(select(AppUser).where(AppUser.id == actor_id).with_for_update())
        if actor is None or not actor.is_active or actor.role != 'provider':
            session.add(CohortReadAudit(
                actor_id=actor_id, request_id=request_id, created_at=clock(),
                action='provider.risk.read', result='denied', reason='role_not_allowed',
            ))
            session.commit()
            raise HTTPException(403, 'Provider cohort access is not permitted', headers=trace)

        assignments = session.scalars(
            select(ProviderAssignment)
            .where(ProviderAssignment.provider_id == actor_id, ProviderAssignment.revoked_at.is_(None))
            .order_by(ProviderAssignment.id)
            .with_for_update()
        ).all()
        as_of = clock()
        snapshot = _build_snapshot(session, assignments, as_of, change_threshold, dose_threshold)
        session.add(CohortReadAudit(
            actor_id=actor_id, request_id=request_id, created_at=as_of,
            action='provider.risk.read', result='read',
        ))
        session.commit()
        return snapshot
    except SQLAlchemyError:
        session.rollback()
        logger.error('Provider cohort transaction failed for request %s', request_id)
        raise HTTPException(500, 'Provider cohort could not be loaded', headers=trace) from None
