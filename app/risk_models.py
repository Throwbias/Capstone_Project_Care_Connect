from uuid import UUID

from sqlalchemy import String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base
from .models import Identity


class CohortReadAudit(Identity, Base):
    __tablename__ = 'cohort_read_audit'

    actor_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    action: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[UUID] = mapped_column(Uuid, unique=True)
