"""Record care-plan revisions and enforce one active plan per patient."""

from alembic import context, op
import sqlalchemy as sa


revision = '2fe9be702d14'
down_revision = '8ac41e5d2673'
branch_labels = None
depends_on = None


def upgrade():
    if not context.is_offline_mode():
        duplicate_active = op.get_bind().execute(sa.text(
            "SELECT patient_id FROM care_plan WHERE status = 'active' "
            'GROUP BY patient_id HAVING COUNT(*) > 1'
        )).first()
        if duplicate_active is not None:
            raise RuntimeError('Resolve patients with multiple active care plans before applying this revision')

    active = sa.text("status = 'active'")
    op.create_index(
        'uq_care_plan_one_active_per_patient',
        'care_plan',
        ['patient_id'],
        unique=True,
        sqlite_where=active,
        postgresql_where=active,
    )
    op.create_table(
        'care_plan_revision',
        sa.Column('plan_id', sa.Uuid(), primary_key=True),
        sa.Column('revised_from_id', sa.Uuid(), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['plan_id'], ['care_plan.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['revised_from_id'], ['care_plan.id'], ondelete='RESTRICT'),
        sa.CheckConstraint(
            'revised_from_id IS NULL OR revised_from_id <> plan_id',
            name='ck_care_plan_revision_source',
        ),
    )
    op.create_index('ix_care_plan_revision_revised_from_id', 'care_plan_revision', ['revised_from_id'])


def downgrade():
    op.drop_index('ix_care_plan_revision_revised_from_id', table_name='care_plan_revision')
    op.drop_table('care_plan_revision')
    op.drop_index('uq_care_plan_one_active_per_patient', table_name='care_plan')
