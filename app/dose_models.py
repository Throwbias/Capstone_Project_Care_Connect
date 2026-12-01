from datetime import date, datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base
from .models import Identity, UTCDateTime


class MedicationDose(Identity, Base):
    __tablename__ = 'medication_dose'
    medication_id: Mapped[UUID] = mapped_column(ForeignKey('medication.id', ondelete='RESTRICT'))
    scheduled_at: Mapped[datetime] = mapped_column(UTCDateTime())
    status: Mapped[str | None] = mapped_column(String(16))
    recorded_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    __table_args__ = (
        UniqueConstraint('medication_id', 'scheduled_at', name='uq_medication_dose_schedule'),
        CheckConstraint("status IN ('taken', 'delayed', 'missed')", name='ck_medication_dose_status'),
        CheckConstraint(
            '(status IS NULL AND recorded_at IS NULL) OR '
            '(status IS NOT NULL AND recorded_at IS NOT NULL)',
            name='ck_medication_dose_recorded',
        ),
    )


class AdherenceAlert(Identity, Base):
    __tablename__ = 'adherence_alert'
    patient_id: Mapped[UUID] = mapped_column(ForeignKey('patient.id', ondelete='RESTRICT'))
    streak_started_on: Mapped[date]
    streak_through_on: Mapped[date]
    threshold_percent: Mapped[int]
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    acknowledged_by: Mapped[UUID | None]
    __table_args__ = (
        UniqueConstraint('patient_id', 'streak_started_on', name='uq_adherence_alert_streak'),
        CheckConstraint('streak_through_on >= streak_started_on', name='ck_adherence_alert_dates'),
        CheckConstraint('threshold_percent BETWEEN 0 AND 100', name='ck_adherence_alert_threshold'),
    )
