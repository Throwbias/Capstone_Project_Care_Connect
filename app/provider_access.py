import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import NoReturn, TypeVar
from uuid import UUID, uuid4

from fastapi import HTTPException, Response
from sqlalchemy import Select, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import AppUser, AuditEvent, Patient, PatientAccount, ProviderAssignment
from .risk_models import CohortReadAudit

logger = logging.getLogger(__name__)
_PatientSelection = TypeVar('_PatientSelection', UUID, Patient)


def get_decision_clock() -> Callable[[], datetime]:
    return lambda: datetime.now(UTC)


def deny_provider_request(
    session: Session,
    audit: AuditEvent,
    reason: str,
    status_code: int,
    detail: str,
) -> NoReturn:
    request_id = str(audit.request_id)
    audit.result = 'denied'
    audit.reason = reason
    session.add(audit)
    session.commit()
    raise HTTPException(status_code, detail, headers={'X-Request-ID': request_id})


def _select_available_patient(
    session: Session, audit: AuditEvent, statement: Select[tuple[_PatientSelection]],
) -> _PatientSelection:
    patient = session.scalar(
        statement.where(Patient.id == audit.patient_id, Patient.inactive_at.is_(None)).with_for_update()
    )
    if patient is None:
        deny_provider_request(session, audit, 'patient_unavailable', 404, 'Patient not found')
    return patient


def require_available_patient(session: Session, audit: AuditEvent) -> None:
    _select_available_patient(session, audit, select(Patient.id))


def load_available_patient(session: Session, audit: AuditEvent) -> Patient:
    return _select_available_patient(session, audit, select(Patient))


def _load_assignments(
    session: Session, actor_id: UUID, patient_id: UUID | None,
) -> Sequence[ProviderAssignment]:
    statement = select(ProviderAssignment).where(
        ProviderAssignment.provider_id == actor_id,
        ProviderAssignment.revoked_at.is_(None),
    )
    if patient_id is not None:
        statement = statement.where(ProviderAssignment.patient_id == patient_id)
    return session.scalars(statement.order_by(ProviderAssignment.id).with_for_update()).all()


def _is_current(assignment: ProviderAssignment, when: datetime) -> bool:
    return assignment.starts_at <= when and (assignment.ends_at is None or when < assignment.ends_at)


def _request_scope(
    session: Session, actor_id: UUID, clock: Callable[[], datetime],
    allowed_roles: tuple[str, ...], patient_id: UUID | None = None,
) -> tuple[str | None, datetime, set[UUID]]:
    actor = session.scalar(select(AppUser).where(AppUser.id == actor_id).with_for_update())
    if actor is None or not actor.is_active or actor.role not in allowed_roles:
        return None, clock(), set()
    assignments = _load_assignments(session, actor_id, patient_id) if actor.role == 'provider' else ()
    decided_at = clock()
    eligible_ids = {assignment.patient_id for assignment in assignments if _is_current(assignment, decided_at)}
    return actor.role, decided_at, eligible_ids


@contextmanager
def _audited_transaction(
    session: Session, response: Response, operation: str,
) -> Iterator[tuple[UUID, dict[str, str]]]:
    request_id = uuid4()
    trace = {'X-Request-ID': str(request_id)}
    response.headers.update(trace)
    try:
        if session.get_bind().dialect.name == 'sqlite':
            # Reserve SQLite's writer before reading authorization or writing an audit.
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        yield request_id, trace
    except SQLAlchemyError:
        session.rollback()
        logger.error('%s transaction failed for request %s', operation, request_id)
        raise HTTPException(500, f'{operation} could not be completed', headers=trace) from None


@contextmanager
def provider_request(
    session: Session,
    actor_id: UUID,
    patient_id: UUID,
    clock: Callable[[], datetime],
    response: Response,
    *,
    action: str,
    operation: str,
    allowed_roles: tuple[str, ...] = ('provider',),
    require_patient: bool = True,
) -> Iterator[AuditEvent]:
    with _audited_transaction(session, response, operation) as (request_id, _):
        role, decided_at, eligible_ids = _request_scope(session, actor_id, clock, allowed_roles, patient_id)
        audit = AuditEvent(
            actor_id=actor_id,
            patient_id=patient_id,
            action=action,
            result='denied',
            request_id=request_id,
            created_at=decided_at,
        )
        forbidden = f'{operation} is not permitted'
        if role is None:
            deny_provider_request(session, audit, 'role_not_allowed', 403, forbidden)
        if role == 'patient':
            owner = session.scalar(select(PatientAccount.patient_id).where(PatientAccount.user_id == actor_id).with_for_update())
            if owner != patient_id:
                deny_provider_request(session, audit, 'outside_patient_account', 403, forbidden)
        if role == 'provider' and patient_id not in eligible_ids:
            deny_provider_request(session, audit, 'no_active_assignment', 403, forbidden)

        if require_patient:
            require_available_patient(session, audit)

        yield audit
        session.add(audit)
        session.commit()


@contextmanager
def cohort_request(
    session: Session,
    actor_id: UUID,
    clock: Callable[[], datetime],
    response: Response,
    *,
    action: str,
    operation: str,
    allowed_roles: tuple[str, ...] = ('provider',),
) -> Iterator[tuple[datetime, set[UUID] | None]]:
    with _audited_transaction(session, response, operation) as (request_id, trace):
        role, decided_at, eligible_ids = _request_scope(session, actor_id, clock, allowed_roles)
        audit = CohortReadAudit(actor_id=actor_id, request_id=request_id, created_at=decided_at, action=action)
        if role is None:
            audit.result = 'denied'
            audit.reason = 'role_not_allowed'
            session.add(audit)
            session.commit()
            raise HTTPException(403, f'{operation} is not permitted', headers=trace)

        # None is the explicitly granted registry-wide admin scope.
        yield decided_at, eligible_ids if role == 'provider' else None
        audit.result = 'read'
        session.add(audit)
        session.commit()
