"""Add scheduled medication doses and adherence alerts."""

import sqlalchemy as sa
from alembic import op

revision = '8ac41e5d2673'
down_revision = 'f5e34bc12a86'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'medication_dose',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('medication_id', sa.Uuid(), sa.ForeignKey('medication.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('scheduled_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(16), nullable=True),
        sa.Column('recorded_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('medication_id', 'scheduled_at', name='uq_medication_dose_schedule'),
        sa.CheckConstraint("status IN ('taken', 'delayed', 'missed')", name='ck_medication_dose_status'),
        sa.CheckConstraint(
            '(status IS NULL AND recorded_at IS NULL) OR (status IS NOT NULL AND recorded_at IS NOT NULL)',
            name='ck_medication_dose_recorded',
        ),
    )
    op.create_table(
        'adherence_alert',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('patient_id', sa.Uuid(), sa.ForeignKey('patient.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('streak_started_on', sa.Date(), nullable=False),
        sa.Column('streak_through_on', sa.Date(), nullable=False),
        sa.Column('threshold_percent', sa.Integer(), nullable=False),
        sa.UniqueConstraint('patient_id', 'streak_started_on', name='uq_adherence_alert_streak'),
        sa.CheckConstraint('streak_through_on >= streak_started_on', name='ck_adherence_alert_dates'),
        sa.CheckConstraint('threshold_percent BETWEEN 0 AND 100', name='ck_adherence_alert_threshold'),
    )


def downgrade() -> None:
    op.drop_table('adherence_alert')
    op.drop_table('medication_dose')
