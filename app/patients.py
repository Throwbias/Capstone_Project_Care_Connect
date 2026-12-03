from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .models import Patient
from .provider_access import (
    cohort_request, deny_provider_request, get_decision_clock, load_available_patient, provider_request,
)
from .schemas import PatientCreate, PatientRead, PatientUpdate

router = APIRouter(prefix='/api/v1/patients', tags=['Patients'])
ActorId = Annotated[UUID, Depends(authenticated_actor_id)]
DatabaseSession = Annotated[Session, Depends(get_session)]
DecisionClock = Annotated[Callable[[], datetime], Depends(get_decision_clock)]
_REGISTRY_READ_ROLES = ('admin', 'provider')
_REGISTRY_CONTACT_ROLES = ('admin', 'provider')
_REGISTRY_IDENTITY_ROLES = ('admin',)
_REGISTRY_LIFECYCLE_ROLES = ('admin',)
_PATIENT_EDIT_ROLES = {
    'email': _REGISTRY_CONTACT_ROLES,
    'phone': _REGISTRY_CONTACT_ROLES,
    'first_name': _REGISTRY_IDENTITY_ROLES,
    'last_name': _REGISTRY_IDENTITY_ROLES,
    'date_of_birth': _REGISTRY_IDENTITY_ROLES,
    'status': _REGISTRY_LIFECYCLE_ROLES,
}


@router.post('', response_model=PatientRead, status_code=201)
def create_patient(
    data: PatientCreate, response: Response, actor_id: ActorId,
    session: DatabaseSession, clock: DecisionClock,
):
    patient_id = uuid4()
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='patient.create', operation='Patient registration',
        allowed_roles=('admin',), require_patient=False,
    ) as audit:
        patient = Patient(id=patient_id, created_at=audit.created_at, **data.model_dump())
        try:
            # Preserve the denial audit if a concurrent registration owns this number.
            with session.begin_nested():
                session.add(patient)
                session.flush()
        except IntegrityError:
            deny_provider_request(
                session, audit, 'patient_record_conflict', 409, 'Patient record conflicts with existing data',
            )
        result = PatientRead.model_validate(patient)
        audit.result = 'created'
    return result


@router.get('', response_model=list[PatientRead])
def list_patients(
    response: Response, actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    with cohort_request(
        session, actor_id, clock, response, action='patient.list',
        operation='Patient registry access', allowed_roles=_REGISTRY_READ_ROLES,
    ) as (_, patient_ids):
        statement = select(Patient).where(Patient.inactive_at.is_(None))
        if patient_ids is not None:
            statement = statement.where(Patient.id.in_(patient_ids))
        patients = session.scalars(statement.order_by(Patient.created_at, Patient.id).offset(offset).limit(limit))
        result = [PatientRead.model_validate(patient) for patient in patients]
    return result


@router.get('/{patient_id}', response_model=PatientRead)
def read_patient(
    patient_id: UUID, response: Response, actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='patient.read', operation='Patient access', allowed_roles=_REGISTRY_READ_ROLES, require_patient=False,
    ) as audit:
        result = PatientRead.model_validate(load_available_patient(session, audit))
        audit.result = 'read'
    return result


@router.patch('/{patient_id}', response_model=PatientRead)
def update_patient(
    patient_id: UUID, data: PatientUpdate, response: Response,
    actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
):
    changes = data.model_dump(exclude_unset=True)
    allowed_roles = tuple(
        role for role in ('admin', 'provider')
        if all(role in _PATIENT_EDIT_ROLES.get(field, ()) for field in changes)
    )
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='patient.update', operation='Patient update', allowed_roles=allowed_roles,
    ) as audit:
        patient = session.get(Patient, patient_id)
        for field, value in changes.items():
            setattr(patient, field, value)
        result = PatientRead.model_validate(patient)
        audit.result = 'updated'
    return result


@router.delete('/{patient_id}', status_code=204)
def archive_patient(
    patient_id: UUID, response: Response, actor_id: ActorId, session: DatabaseSession, clock: DecisionClock,
):
    with provider_request(
        session, actor_id, patient_id, clock, response,
        action='patient.archive', operation='Patient archive', allowed_roles=('admin',),
    ) as audit:
        patient = session.get(Patient, patient_id)
        patient.status = 'inactive'
        patient.inactive_at = audit.created_at
        audit.result = 'archived'
    return Response(status_code=204, headers=dict(response.headers))
