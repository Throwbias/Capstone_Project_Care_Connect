from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .dose_models import AdherenceAlert
from .models import VitalSigns
from .provider_access import deny_provider_request, get_decision_clock, provider_request


router = APIRouter(prefix='/api/v1/patients', tags=['Provider inputs'])
DatabaseSession = Annotated[Session, Depends(get_session)]
ActorId = Annotated[UUID, Depends(authenticated_actor_id)]
DecisionClock = Annotated[Callable[[], datetime], Depends(get_decision_clock)]


class HeartRateRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')

    measured_at: AwareDatetime
    value: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3, allow_inf_nan=False)]

    @field_validator('measured_at')
    @classmethod
    def normalize_measurement_time(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError('Measurement time must have a valid UTC equivalent') from None


class HeartRateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    patient_id: UUID
    measured_at: datetime
    value: Decimal
    kind: Literal['heart_rate']
    unit: Literal['bpm']


class AlertAcknowledgementRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    patient_id: UUID
    acknowledged_at: datetime
    acknowledged_by: UUID


@router.post('/{patient_id}/vital-signs', response_model=HeartRateRead, status_code=201)
def record_heart_rate(
    patient_id: UUID,
    data: HeartRateRecord,
    response: Response,
    actor_id: ActorId,
    session: DatabaseSession,
    clock: DecisionClock,
) -> HeartRateRead:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='vital_sign.create', operation='Vital sign recording', allowed_roles=('provider', 'patient'),
    ) as audit:
        if data.measured_at > audit.created_at:
            deny_provider_request(
                session, audit, 'future_measurement', 422, 'Measurement time cannot be in the future',
            )

        reading = VitalSigns(
            patient_id=patient_id,
            measured_at=data.measured_at,
            kind='heart_rate',
            value=data.value.quantize(Decimal('0.001')),
            unit='bpm',
        )
        session.add(reading)
        session.flush()
        result = HeartRateRead.model_validate(reading)
        audit.result = 'created'
    return result


@router.put(
    '/{patient_id}/adherence/alerts/{alert_id}/acknowledgement',
    response_model=AlertAcknowledgementRead,
)
def acknowledge_adherence_alert(
    patient_id: UUID,
    alert_id: UUID,
    response: Response,
    actor_id: ActorId,
    session: DatabaseSession,
    clock: DecisionClock,
) -> AlertAcknowledgementRead:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='adherence.alert.acknowledge', operation='Alert acknowledgement',
    ) as audit:
        alert = session.scalar(
            select(AdherenceAlert)
            .where(AdherenceAlert.id == alert_id, AdherenceAlert.patient_id == patient_id)
            .with_for_update()
        )
        if alert is None:
            deny_provider_request(session, audit, 'alert_unavailable', 404, 'Alert not found')

        audit.result = 'unchanged'
        if alert.acknowledged_at is None:
            alert.acknowledged_at = audit.created_at
            alert.acknowledged_by = actor_id
            audit.result = 'acknowledged'
        result = AlertAcknowledgementRead.model_validate(alert)
    return result
