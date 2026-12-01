from collections.abc import Callable
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .models import CarePlan
from .plan_versions import CarePlanRevision
from .provider_access import deny_provider_request, get_decision_clock, provider_request

router = APIRouter(prefix='/api/v1/patients', tags=['Care plans'])


CarePlanTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class CarePlanCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: CarePlanTitle
    starts_on: date
    ends_on: date | None = None
    review_on: date | None = None

    @model_validator(mode='after')
    def validate_dates(self):
        if self.ends_on is not None and self.ends_on < self.starts_on:
            raise ValueError('Care plan end date must be on or after its start date')
        if self.review_on is not None and self.review_on < self.starts_on:
            raise ValueError('Care plan review date must be on or after its start date')
        return self


class CarePlanRead(CarePlanCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    patient_id: UUID
    status: str
    created_at: datetime
    revised_from_id: UUID | None = None
    published_at: datetime | None = None


class CarePlanPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: CarePlanTitle | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    review_on: date | None = None

    @model_validator(mode='after')
    def validate_changes(self):
        if not self.model_fields_set:
            raise ValueError('Supply at least one care plan field')
        for required in ('title', 'starts_on'):
            if required in self.model_fields_set and getattr(self, required) is None:
                raise ValueError(f'{required} cannot be null')
        return self


def _plan_query():
    return select(CarePlan, CarePlanRevision).outerjoin(
        CarePlanRevision, CarePlanRevision.plan_id == CarePlan.id,
    )


def _find_plan(session, audit, patient_id, plan_id):
    row = session.execute(
        _plan_query().where(CarePlan.patient_id == patient_id, CarePlan.id == plan_id)
    ).one_or_none()
    if row is None:
        deny_provider_request(session, audit, 'plan_unavailable', 404, 'Care plan not found')
    return row


def _plan_response(plan, revision):
    result = CarePlanRead.model_validate(plan)
    if revision is not None:
        result.revised_from_id = revision.revised_from_id
        result.published_at = revision.published_at
    return result


@router.post(
    '/{patient_id}/care-plans',
    response_model=CarePlanRead,
    status_code=201,
    responses={
        401: {'description': 'Bearer authentication required'},
        403: {'description': 'Provider lacks current authorization for the patient'},
        404: {'description': 'Assigned patient unavailable'},
        500: {'description': 'Care plan transaction could not be completed'},
        503: {'description': 'Authentication unavailable'},
    },
)
def create_care_plan(
    patient_id: UUID,
    data: CarePlanCreate,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.create', operation='Care plan creation',
    ) as audit:
        plan = CarePlan(patient_id=patient_id, created_at=audit.created_at, **data.model_dump())
        session.add(plan)
        session.flush()
        result = CarePlanRead.model_validate(plan)
        audit.result = 'created'
    return result


@router.get('/{patient_id}/care-plans', response_model=list[CarePlanRead])
def list_care_plans(
    patient_id: UUID,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.list', operation='Care plan access',
    ) as audit:
        plans = session.execute(
            _plan_query()
            .where(CarePlan.patient_id == patient_id)
            .order_by(CarePlan.created_at, CarePlan.id)
            .offset(offset)
            .limit(limit)
        )
        result = [_plan_response(plan, revision) for plan, revision in plans]
        audit.result = 'read'
    return result


@router.get('/{patient_id}/care-plans/{plan_id}', response_model=CarePlanRead)
def read_care_plan(
    patient_id: UUID,
    plan_id: UUID,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.read', operation='Care plan access',
    ) as audit:
        plan, revision = _find_plan(session, audit, patient_id, plan_id)
        result = _plan_response(plan, revision)
        audit.result = 'read'
    return result


@router.patch(
    '/{patient_id}/care-plans/{plan_id}',
    response_model=CarePlanRead,
    responses={201: {'description': 'Revision draft created'}},
)
def edit_care_plan(
    patient_id: UUID,
    plan_id: UUID,
    data: CarePlanPatch,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.edit', operation='Care plan update',
    ) as audit:
        plan, revision = _find_plan(session, audit, patient_id, plan_id)
        if (
            plan.status == 'archived'
            and (revision is None or revision.published_at is None)
        ):
            deny_provider_request(session, audit, 'archived_draft', 409, 'An archived draft cannot be edited')

        fields = {key: getattr(plan, key) for key in CarePlanCreate.model_fields}
        fields.update(data.model_dump(exclude_unset=True))
        try:
            valid_data = CarePlanCreate.model_validate(fields)
        except ValidationError:
            deny_provider_request(
                session, audit, 'invalid_plan_dates', 422,
                'Care plan end and review dates must be on or after its start date',
            )

        if plan.status == 'draft':
            for key, value in valid_data.model_dump().items():
                setattr(plan, key, value)
            audit.result = 'updated'
        else:
            original_id = plan.id
            plan = CarePlan(patient_id=patient_id, created_at=audit.created_at, **valid_data.model_dump())
            session.add(plan)
            session.flush()
            revision = CarePlanRevision(plan_id=plan.id, revised_from_id=original_id)
            session.add(revision)
            response.status_code = 201
            audit.result = 'revised'
        result = _plan_response(plan, revision)
    return result


@router.put('/{patient_id}/care-plans/{plan_id}/activation', response_model=CarePlanRead)
def activate_care_plan(
    patient_id: UUID,
    plan_id: UUID,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.activate', operation='Care plan activation',
    ) as audit:
        plan, revision = _find_plan(session, audit, patient_id, plan_id)
        if plan.status not in ('draft', 'active'):
            deny_provider_request(session, audit, 'plan_not_draft', 409, 'Only a draft can be activated')
        if plan.status == 'draft':
            previous = session.scalar(
                select(CarePlan).where(CarePlan.patient_id == patient_id, CarePlan.status == 'active')
            )
            if previous is not None:
                previous.status = 'archived'
                session.flush()
            if revision is None:
                revision = CarePlanRevision(plan_id=plan.id)
                session.add(revision)
            revision.published_at = audit.created_at
            plan.status = 'active'
        audit.result = 'activated'
        result = _plan_response(plan, revision)
    return result


@router.delete('/{patient_id}/care-plans/{plan_id}', status_code=204)
def archive_care_plan(
    patient_id: UUID,
    plan_id: UUID,
    response: Response,
    actor_id: Annotated[UUID, Depends(authenticated_actor_id)],
    session: Annotated[Session, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_decision_clock)],
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='care_plan.archive', operation='Care plan archive',
    ) as audit:
        plan, _ = _find_plan(session, audit, patient_id, plan_id)
        plan.status = 'archived'
        audit.result = 'archived'
    return Response(status_code=204, headers=dict(response.headers))
