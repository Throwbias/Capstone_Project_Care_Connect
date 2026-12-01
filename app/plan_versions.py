from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base
from .models import CarePlan, UTCDateTime


class CarePlanRevision(Base):
    __tablename__ = 'care_plan_revision'

    plan_id: Mapped[UUID] = mapped_column(ForeignKey('care_plan.id', ondelete='RESTRICT'), primary_key=True)
    revised_from_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('care_plan.id', ondelete='RESTRICT'), index=True,
    )
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    __table_args__ = (
        CheckConstraint('revised_from_id IS NULL OR revised_from_id <> plan_id', name='ck_care_plan_revision_source'),
    )


Index(
    'uq_care_plan_one_active_per_patient',
    CarePlan.patient_id,
    unique=True,
    sqlite_where=text("status = 'active'"),
    postgresql_where=text("status = 'active'"),
)
