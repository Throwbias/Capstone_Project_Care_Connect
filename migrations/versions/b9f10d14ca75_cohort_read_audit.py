"""Record provider cohort reads without a patient-specific target."""

from alembic import op
import sqlalchemy as sa


revision = 'b9f10d14ca75'
down_revision = '48e17cb6a203'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'cohort_read_audit',
        sa.Column('actor_id', sa.Uuid(), nullable=False),
        sa.Column('action', sa.String(length=64), nullable=False),
        sa.Column('result', sa.String(length=16), nullable=False),
        sa.Column('reason', sa.String(length=64), nullable=True),
        sa.Column('request_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('request_id'),
    )
    op.create_index('ix_cohort_read_audit_actor_id', 'cohort_read_audit', ['actor_id'])


def downgrade():
    op.drop_index('ix_cohort_read_audit_actor_id', table_name='cohort_read_audit')
    op.drop_table('cohort_read_audit')
