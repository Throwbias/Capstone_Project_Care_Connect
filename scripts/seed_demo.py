"""Populate a disposable, migrated SQLite database with fictional demo data."""

import argparse
import json
from datetime import UTC, date, datetime, time, timedelta
from os import getenv
from pathlib import Path
from secrets import token_urlsafe
from zoneinfo import ZoneInfo

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rehearsal', action='store_true', help='Leave Cedar’s final due dose ready to record and alert unopened.')
    rehearsal = parser.parse_args().rehearsal
    try:
        url = make_url(getenv('DATABASE_URL', ''))
    except ArgumentError:
        raise SystemExit('Set DATABASE_URL to the disposable SQLite file you migrated.') from None
    if (
        url.drivername != 'sqlite' or url.query or not url.database
        or not Path(url.database).is_file()
    ):
        raise SystemExit('Set DATABASE_URL to an existing disposable SQLite file, then apply Alembic.')

    # Load database code after validating DATABASE_URL.
    from app.auth import hash_password
    from app.database import engine
    from app.dose_models import AdherenceAlert, MedicationDose
    from app.models import AppUser, CarePlan, Medication, Patient, PatientAccount, PrototypeCredential, ProviderAssignment, VitalSigns
    from app.plan_versions import CarePlanRevision

    chicago = ZoneInfo('America/Chicago')
    today = datetime.now(chicago).date()

    def at_noon(days_ago: int) -> datetime:
        return datetime.combine(today - timedelta(days=days_ago), time(12), chicago).astimezone(UTC)

    credentials = {}
    migration_dir = Path(__file__).resolve().parents[1] / 'migrations'
    heads = set(ScriptDirectory(str(migration_dir)).get_heads())
    with Session(engine) as session, session.begin():
        connection = session.connection()
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        if set(MigrationContext.configure(connection).get_current_heads()) != heads:
            raise SystemExit('Apply Alembic to the current head before loading fictional records.')
        if (
            session.scalar(select(AppUser.id).limit(1)) is not None
            or session.scalar(select(Patient.id).limit(1)) is not None
        ):
            raise SystemExit('Use a fresh migrated SQLite file without patient records or user accounts.')

        for role in ('admin', 'provider', 'patient'):
            user = AppUser(role=role, is_active=True)
            session.add(user)
            session.flush()
            username = f'demo-{role}'
            password = token_urlsafe(24)
            salt, digest = hash_password(password)
            session.add(PrototypeCredential(
                user_id=user.id, username=username, password_salt=salt, password_digest=digest,
            ))
            credentials[role] = {'username': username, 'password': password}
            if role == 'patient':
                patient_user_id = user.id
            if role == 'provider':
                provider_id = user.id

        for number, name, comparison, recent, dose_status in (
            ('DEMO-101', 'Maple', 60, 60, 'taken'),
            ('DEMO-102', 'Cedar', 60, 85, 'missed'),
        ):
            patient = Patient(
                record_number=number, first_name='Synthetic', last_name=name, date_of_birth=date(1980, 1, 1),
            )
            session.add(patient)
            session.flush()
            if name == 'Cedar':
                session.add(PatientAccount(user_id=patient_user_id, patient_id=patient.id))
            session.add(ProviderAssignment(provider_id=provider_id, patient_id=patient.id, starts_at=at_noon(21)))
            for days_ago, reading in ((9, comparison), (2, recent)):
                session.add(VitalSigns(
                    patient_id=patient.id, measured_at=at_noon(days_ago), kind='heart_rate', unit='bpm', value=reading,
                ))

            plan = CarePlan(
                patient_id=patient.id, title='Fictional demo care plan', status='active', starts_on=at_noon(14).date(),
            )
            session.add(plan)
            session.flush()
            session.add(CarePlanRevision(plan_id=plan.id, published_at=at_noon(14)))
            medication = Medication(
                patient_id=patient.id, care_plan_id=plan.id, name='Fictional demo medication',
                dose_amount=1, dose_unit='unit', route='oral', frequency='daily', starts_on=plan.starts_on,
            )
            session.add(medication)
            session.flush()
            for days_ago in range(1, 8):
                due = at_noon(days_ago)
                pending = rehearsal and name == 'Cedar' and days_ago == 1
                session.add(MedicationDose(
                    medication_id=medication.id, scheduled_at=due, status=None if pending else dose_status, recorded_at=None if pending else due,
                ))
            if dose_status == 'missed' and not rehearsal:
                session.add(AdherenceAlert(
                    patient_id=patient.id, streak_started_on=today - timedelta(days=7),
                    streak_through_on=today - timedelta(days=1), threshold_percent=80,
                ))

    print(json.dumps(credentials, indent=2))


if __name__ == '__main__':
    main()
