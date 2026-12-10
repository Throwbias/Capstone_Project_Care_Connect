from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy import select

from .dose_models import MedicationDose
from .models import CarePlan, Medication, Patient, PatientAccount
from .provider_access import provider_request
from .provider_inputs import ActorId, DatabaseSession, DecisionClock

router = APIRouter(tags=['Patient portal'])


@router.get('/portal/', include_in_schema=False)
def portal_page():
    return FileResponse(Path(__file__).with_name('portal.html'))


@router.get('/api/v1/portal/me')
def portal_summary(actor_id: ActorId, session: DatabaseSession, clock: DecisionClock, response: Response):
    patient_id = session.scalar(select(PatientAccount.patient_id).where(PatientAccount.user_id == actor_id))
    if patient_id is None:
        raise HTTPException(403, 'A linked patient account is required')
    with provider_request(
        session, actor_id, patient_id, clock, response, action='portal.summary.read',
        operation='Patient portal', allowed_roles=('patient',),
    ) as audit:
        patient = session.get(Patient, patient_id)
        plan = session.scalar(select(CarePlan).where(CarePlan.patient_id == patient_id, CarePlan.status == 'active'))
        doses = session.execute(
            select(Medication.name, MedicationDose)
            .join(MedicationDose, MedicationDose.medication_id == Medication.id)
            .where(Medication.patient_id == patient_id, MedicationDose.scheduled_at <= audit.created_at)
            .order_by(MedicationDose.scheduled_at.desc(), MedicationDose.id).limit(50)
        )
        result = {
            'patient_id': patient_id, 'name': f'{patient.first_name} {patient.last_name}',
            'plan': {'title': plan.title, 'starts_on': plan.starts_on, 'review_on': plan.review_on} if plan else None,
            'doses': [{'id': dose.id, 'medication': name, 'scheduled_at': dose.scheduled_at,
                       'status': dose.status} for name, dose in doses],
        }
        audit.result = 'read'
    return result
