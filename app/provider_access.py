import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import NoReturn
from uuid import UUID, uuid4

from fastapi import HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import AppUser, AuditEvent, Patient, ProviderAssignment

logger = logging.getLogger(__name__)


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
) -> Iterator[AuditEvent]:
    request_id = uuid4()
    response.headers['X-Request-ID'] = str(request_id)

    try:
        if session.get_bind().dialect.name == 'sqlite':
            # Reserve SQLite's writer before reading the role and assignment.
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')

        actor = session.scalar(select(AppUser).where(AppUser.id == actor_id).with_for_update())
        allowed_role = actor is not None and actor.is_active and actor.role == 'provider'
        assignments = ()
        if allowed_role:
            assignments = session.scalars(
                select(ProviderAssignment)
                .where(
                    ProviderAssignment.provider_id == actor_id,
                    ProviderAssignment.patient_id == patient_id,
                    ProviderAssignment.revoked_at.is_(None),
                )
                .order_by(ProviderAssignment.id)
                .with_for_update()
            ).all()

        decided_at = clock()
        audit = AuditEvent(
            actor_id=actor_id,
            patient_id=patient_id,
            action=action,
            result='denied',
            request_id=request_id,
            created_at=decided_at,
        )
        forbidden = f'{operation} is not permitted'
        if not allowed_role:
            deny_provider_request(session, audit, 'role_not_allowed', 403, forbidden)
        if not any(
            assignment.starts_at <= decided_at
            and (assignment.ends_at is None or decided_at < assignment.ends_at)
            for assignment in assignments
        ):
            deny_provider_request(session, audit, 'no_active_assignment', 403, forbidden)

        available_patient_id = session.scalar(
            select(Patient.id)
            .where(Patient.id == patient_id, Patient.inactive_at.is_(None))
            .with_for_update()
        )
        if available_patient_id is None:
            deny_provider_request(session, audit, 'patient_unavailable', 404, 'Patient not found')

        yield audit
        session.add(audit)
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        logger.error('%s transaction failed for request %s', operation, request_id)
        raise HTTPException(
            500, f'{operation} could not be completed', headers={'X-Request-ID': str(request_id)}
        ) from None
