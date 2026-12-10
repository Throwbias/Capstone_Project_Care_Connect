import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from os import getenv
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .dose_models import AdherenceAlert, MedicationDose
from .models import Medication, Patient
from .provider_access import deny_provider_request, get_decision_clock, provider_request

router = APIRouter(prefix='/api/v1/patients', tags=['Medication adherence'])
logger = logging.getLogger(__name__)
CHICAGO = ZoneInfo('America/Chicago')
COUNTED_STATUSES = {'taken', 'delayed'}

DoseStatus = Literal['taken', 'delayed', 'missed']
DatabaseSession = Annotated[Session, Depends(get_session)]
ActorId = Annotated[UUID, Depends(authenticated_actor_id)]
DecisionClock = Annotated[Callable[[], datetime], Depends(get_decision_clock)]


class DoseSchedule(BaseModel):
    model_config = ConfigDict(extra='forbid')

    scheduled_at: AwareDatetime

    @field_validator('scheduled_at')
    @classmethod
    def normalize_schedule_time(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError('Scheduled time must have a valid UTC equivalent') from None


class DoseStatusUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    status: DoseStatus


class DoseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    medication_id: UUID
    scheduled_at: datetime
    status: DoseStatus | None
    recorded_at: datetime | None


class AlertRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    streak_started_on: date
    streak_through_on: date
    threshold_percent: int
    created_at: datetime


class AdherenceRead(BaseModel):
    start_date: date
    end_date: date
    scheduled_count: int
    counted_count: int
    score_percent: float | None
    threshold_percent: int
    alerts: list[AlertRead]


def adherence_threshold() -> int:
    try:
        threshold = int(getenv('CARECONNECT_ADHERENCE_THRESHOLD', '80'))
    except ValueError:
        raise HTTPException(503, 'Adherence configuration is unavailable') from None
    if not 0 <= threshold <= 100:
        raise HTTPException(503, 'Adherence configuration is unavailable')
    return threshold


AdherenceThreshold = Annotated[int, Depends(adherence_threshold)]


def _local_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, CHICAGO).astimezone(UTC)


def _date_bounds(start_date: date, end_date: date) -> tuple[datetime, datetime]:
    if start_date > end_date or end_date == date.max:
        raise HTTPException(422, 'Provide an ordered Chicago date range with a valid end boundary')
    return _local_midnight(start_date), _local_midnight(end_date + timedelta(days=1))


def _patient_doses(patient_id: UUID):
    return (
        select(MedicationDose)
        .join(Medication, Medication.id == MedicationDose.medication_id)
        .where(Medication.patient_id == patient_id)
    )


def _low_adherence_streaks(
    doses: Iterable[MedicationDose], threshold: int
) -> Iterator[tuple[date, date]]:
    scheduled_by_day: Counter[date] = Counter()
    counted_by_day: Counter[date] = Counter()
    for dose in doses:
        day = dose.scheduled_at.astimezone(CHICAGO).date()
        scheduled_by_day[day] += 1
        if dose.status in COUNTED_STATUSES:
            counted_by_day[day] += 1

    start = previous = None
    for day in sorted(scheduled_by_day):
        if counted_by_day[day] * 100 >= scheduled_by_day[day] * threshold:
            continue
        if previous is None or (day - previous).days != 1:
            if start is not None and (previous - start).days >= 6:
                yield start, previous
            start = day
        previous = day
    if start is not None and (previous - start).days >= 6:
        yield start, previous


def _evaluate_adherence_alerts(
    engine: Engine, patient_id: UUID, as_of: datetime, threshold: int, request_id: UUID
) -> None:
    completed_before = _local_midnight(as_of.astimezone(CHICAGO).date())
    try:
        with Session(engine) as session:
            if engine.dialect.name == 'sqlite':
                session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            patient = session.scalar(
                select(Patient.id)
                .where(Patient.id == patient_id, Patient.inactive_at.is_(None))
                .with_for_update()
            )
            if patient is None:
                return
            doses = session.scalars(
                _patient_doses(patient_id).where(MedicationDose.scheduled_at < completed_before)
            ).all()
            existing_alerts = session.scalars(
                select(AdherenceAlert).where(AdherenceAlert.patient_id == patient_id)
            ).all()
            for start, end in _low_adherence_streaks(doses, threshold):
                overlapping = [
                    alert for alert in existing_alerts
                    if alert.streak_started_on <= end and start <= alert.streak_through_on
                ]
                if overlapping:
                    for alert in overlapping:
                        alert.streak_through_on = max(end, alert.streak_through_on)
                    continue
                session.add(AdherenceAlert(
                    patient_id=patient_id,
                    streak_started_on=start,
                    streak_through_on=end,
                    threshold_percent=threshold,
                ))
            session.commit()
    except SQLAlchemyError:
        logger.error('Adherence evaluation could not be completed for request %s', request_id)


@router.post('/{patient_id}/medications/{medication_id}/doses', response_model=DoseRead, status_code=201)
def schedule_dose(
    patient_id: UUID, medication_id: UUID, data: DoseSchedule, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='medication.dose.schedule', operation='Dose scheduling',
    ) as audit:
        medication = session.scalar(
            select(Medication.id).where(
                Medication.id == medication_id, Medication.patient_id == patient_id
            )
        )
        if medication is None:
            deny_provider_request(session, audit, 'medication_unavailable', 404, 'Medication not found')

        existing = session.scalar(
            select(MedicationDose.id).where(
                MedicationDose.medication_id == medication_id,
                MedicationDose.scheduled_at == data.scheduled_at,
            )
        )
        if existing is not None:
            deny_provider_request(
                session, audit, 'dose_already_scheduled', 409, 'Dose already scheduled'
            )
        dose = MedicationDose(medication_id=medication_id, scheduled_at=data.scheduled_at)
        session.add(dose)
        session.flush()
        result = DoseRead.model_validate(dose)
        audit.result = 'created'
    return result


@router.put('/{patient_id}/doses/{dose_id}/status', response_model=DoseRead)
def log_dose(
    patient_id: UUID, dose_id: UUID, data: DoseStatusUpdate, response: Response,
    tasks: BackgroundTasks, actor_id: ActorId, session: DatabaseSession,
    clock: DecisionClock, threshold: AdherenceThreshold,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='medication.dose.log', operation='Dose logging', allowed_roles=('provider', 'patient'),
    ) as audit:
        dose = session.scalar(_patient_doses(patient_id).where(MedicationDose.id == dose_id))
        if dose is None:
            deny_provider_request(session, audit, 'dose_unavailable', 404, 'Dose not found')
        if dose.scheduled_at > audit.created_at:
            deny_provider_request(session, audit, 'dose_not_due', 409, 'Dose is not due yet')
        if dose.status is not None and dose.status != data.status:
            deny_provider_request(
                session, audit, 'dose_status_conflict', 409, 'Dose already has a different status'
            )

        audit.result = 'unchanged'
        if dose.status is None:
            dose.status = data.status
            dose.recorded_at = audit.created_at
            audit.result = 'updated'
        result = DoseRead.model_validate(dose)
        request_id, as_of = audit.request_id, audit.created_at
    tasks.add_task(_evaluate_adherence_alerts, session.get_bind().engine, patient_id, as_of, threshold, request_id)
    return result


@router.get('/{patient_id}/doses', response_model=list[DoseRead])
def read_doses(
    patient_id: UUID, start_date: date, end_date: date, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    start, end = _date_bounds(start_date, end_date)
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='medication.dose.list', operation='Dose history',
    ) as audit:
        doses = session.scalars(
            _patient_doses(patient_id)
            .where(MedicationDose.scheduled_at >= start, MedicationDose.scheduled_at < end)
            .order_by(MedicationDose.scheduled_at, MedicationDose.id)
            .limit(limit)
            .offset(offset)
        ).all()
        result = [DoseRead.model_validate(dose) for dose in doses]
        audit.result = 'read'
    return result


@router.get('/{patient_id}/adherence', response_model=AdherenceRead)
def read_adherence(
    patient_id: UUID, start_date: date, end_date: date, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock, threshold: AdherenceThreshold,
):
    start, end = _date_bounds(start_date, end_date)
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='medication.adherence.read', operation='Adherence summary',
    ) as audit:
        statuses = session.scalars(
            _patient_doses(patient_id).with_only_columns(MedicationDose.status).where(
                MedicationDose.scheduled_at >= start,
                MedicationDose.scheduled_at < end,
                MedicationDose.scheduled_at <= audit.created_at,
            )
        ).all()
        alerts = session.scalars(
            select(AdherenceAlert)
            .where(
                AdherenceAlert.patient_id == patient_id,
                AdherenceAlert.streak_started_on <= end_date,
                AdherenceAlert.streak_through_on >= start_date,
            )
            .order_by(AdherenceAlert.streak_started_on, AdherenceAlert.id)
        ).all()
        counted = sum(status in COUNTED_STATUSES for status in statuses)
        result = AdherenceRead(
            start_date=start_date,
            end_date=end_date,
            scheduled_count=len(statuses),
            counted_count=counted,
            score_percent=round(100 * counted / len(statuses), 2) if statuses else None,
            threshold_percent=threshold,
            alerts=[AlertRead.model_validate(alert) for alert in alerts],
        )
        audit.result = 'read'
    return result


@router.post('/{patient_id}/adherence/evaluations', status_code=202)
def queue_adherence_evaluation(
    patient_id: UUID, response: Response, tasks: BackgroundTasks,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock, threshold: AdherenceThreshold,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='medication.adherence.evaluate', operation='Adherence evaluation',
    ) as audit:
        request_id, as_of = audit.request_id, audit.created_at
        audit.result = 'accepted'
    tasks.add_task(_evaluate_adherence_alerts, session.get_bind().engine, patient_id, as_of, threshold, request_id)
    return {'status': 'accepted'}
