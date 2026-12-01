from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .models import AppUser, AuditEvent, ProviderAssignment
from .provider_access import deny_provider_request, get_decision_clock, provider_request, require_available_patient

router = APIRouter(
    prefix='/api/v1/patients/{patient_id}/provider-assignments',
    tags=['Assignment administration'],
)
ActorId = Annotated[UUID, Depends(authenticated_actor_id)]
DatabaseSession = Annotated[Session, Depends(get_session)]
DecisionClock = Annotated[Callable[[], datetime], Depends(get_decision_clock)]


def to_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ValueError('Date and time must have a valid UTC equivalent') from None


UtcInstant = Annotated[AwareDatetime, AfterValidator(to_utc)]


class AssignmentGrant(BaseModel):
    model_config = ConfigDict(extra='forbid')

    provider_id: UUID
    starts_at: UtcInstant
    ends_at: UtcInstant | None = None

    @model_validator(mode='after')
    def check_period(self):
        if self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError('Assignment end must be later than its start')
        return self


class AssignmentEnd(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ends_at: UtcInstant


class AssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider_id: UUID
    patient_id: UUID
    starts_at: datetime
    ends_at: datetime | None
    revoked_at: datetime | None


def _assigned_record(session: Session, audit: AuditEvent, assignment_id: UUID) -> ProviderAssignment:
    assignment = session.scalar(
        select(ProviderAssignment)
        .where(
            ProviderAssignment.id == assignment_id,
            ProviderAssignment.patient_id == audit.patient_id,
        )
        .with_for_update()
    )
    if assignment is None:
        deny_provider_request(session, audit, 'assignment_unavailable', 404, 'Provider assignment not found')
    require_available_patient(session, audit)
    return assignment


@router.post('', response_model=AssignmentRead, status_code=201, responses={200: {'model': AssignmentRead}})
def grant_assignment(
    patient_id: UUID, data: AssignmentGrant, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
) -> AssignmentRead:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='provider_assignment.grant', operation='Provider assignment grant',
        allowed_roles=('admin',), require_patient=False,
    ) as audit:
        # Lock the provider and matching assignment before locking the patient.
        # Clinical requests acquire these resources in the same order.
        provider_id = session.scalar(
            select(AppUser.id)
            .where(AppUser.id == data.provider_id, AppUser.role == 'provider', AppUser.is_active.is_(True))
            .with_for_update()
        )
        if provider_id is None:
            deny_provider_request(session, audit, 'provider_unavailable', 404, 'Active provider not found')
        existing = session.scalar(
            select(ProviderAssignment)
            .where(
                ProviderAssignment.provider_id == provider_id,
                ProviderAssignment.patient_id == patient_id,
                ProviderAssignment.starts_at == data.starts_at,
            )
            .order_by(ProviderAssignment.id)
            .limit(1)
            .with_for_update()
        )
        require_available_patient(session, audit)
        if existing is None:
            existing = ProviderAssignment(
                provider_id=provider_id, patient_id=patient_id,
                starts_at=data.starts_at, ends_at=data.ends_at,
            )
            session.add(existing)
            session.flush()
            audit.result = 'granted'
        elif existing.revoked_at is not None or existing.ends_at != data.ends_at:
            deny_provider_request(
                session, audit, 'assignment_start_exists', 409,
                'An assignment already exists for this provider, patient and start time',
            )
        else:
            response.status_code = 200
            audit.result = 'unchanged'
        result = AssignmentRead.model_validate(existing)
    return result


@router.get('', response_model=list[AssignmentRead])
def list_assignments(
    patient_id: UUID, response: Response, actor_id: ActorId, session: DatabaseSession,
    clock: DecisionClock, limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AssignmentRead]:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='provider_assignment.list', operation='Provider assignment list',
        allowed_roles=('admin',),
    ) as audit:
        rows = session.scalars(
            select(ProviderAssignment)
            .where(ProviderAssignment.patient_id == patient_id)
            .order_by(ProviderAssignment.starts_at, ProviderAssignment.id)
            .offset(offset)
            .limit(limit)
        )
        result = [AssignmentRead.model_validate(assignment) for assignment in rows]
        audit.result = 'read'
    return result


@router.patch('/{assignment_id}', response_model=AssignmentRead)
def end_assignment(
    patient_id: UUID, assignment_id: UUID, data: AssignmentEnd, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
) -> AssignmentRead:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='provider_assignment.end', operation='Provider assignment end',
        allowed_roles=('admin',), require_patient=False,
    ) as audit:
        assignment = _assigned_record(session, audit, assignment_id)
        if assignment.revoked_at is not None:
            deny_provider_request(session, audit, 'assignment_revoked', 409, 'Provider assignment is revoked')
        if data.ends_at <= assignment.starts_at:
            deny_provider_request(session, audit, 'invalid_assignment_end', 422, 'Assignment end must be later than its start')
        if assignment.ends_at is not None and data.ends_at > assignment.ends_at:
            deny_provider_request(session, audit, 'assignment_extension', 409, 'This operation can only shorten the assignment')

        audit.result = 'unchanged'
        if assignment.ends_at != data.ends_at:
            assignment.ends_at = data.ends_at
            audit.result = 'ended'
        result = AssignmentRead.model_validate(assignment)
    return result


@router.put('/{assignment_id}/revocation', response_model=AssignmentRead)
def revoke_assignment(
    patient_id: UUID, assignment_id: UUID, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
) -> AssignmentRead:
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='provider_assignment.revoke', operation='Provider assignment revocation',
        allowed_roles=('admin',), require_patient=False,
    ) as audit:
        assignment = _assigned_record(session, audit, assignment_id)
        audit.result = 'unchanged'
        if assignment.revoked_at is None:
            assignment.revoked_at = audit.created_at
            audit.result = 'revoked'
        result = AssignmentRead.model_validate(assignment)
    return result
