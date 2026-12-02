"""Index vital-sign lookups by patient, kind, and measurement time."""

from alembic import op


revision = '7d240c597a31'
down_revision = 'b9f10d14ca75'
branch_labels = None
depends_on = None


def upgrade():
    # The patient prefix also serves patient-only lookups.
    op.create_index(
        'ix_vital_signs_patient_kind_measured_at',
        'vital_signs',
        ['patient_id', 'kind', 'measured_at'],
    )
    op.drop_index('ix_vital_signs_patient_id', table_name='vital_signs')


def downgrade():
    op.create_index('ix_vital_signs_patient_id', 'vital_signs', ['patient_id'])
    op.drop_index('ix_vital_signs_patient_kind_measured_at', table_name='vital_signs')
