"""Add provider identity, assignments, and audit events.

Revision ID: 61ee95b62f4a
Revises: b32d8c30f67e
"""
from alembic import op
import sqlalchemy as sa

revision = '61ee95b62f4a'
down_revision = 'b32d8c30f67e'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'app_user',
        sa.Column('role', sa.String(32), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'provider_assignment',
        sa.Column('provider_id', sa.Uuid(), nullable=False),
        sa.Column('patient_id', sa.Uuid(), nullable=False),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ends_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            'ends_at IS NULL OR ends_at > starts_at',
            name='ck_provider_assignment_period',
        ),
        sa.ForeignKeyConstraint(['provider_id'], ['app_user.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['patient_id'], ['patient.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_provider_assignment_provider_patient',
        'provider_assignment',
        ['provider_id', 'patient_id'],
    )
    op.create_table(
        'audit_event',
        sa.Column('actor_id', sa.Uuid(), nullable=False),
        sa.Column('patient_id', sa.Uuid(), nullable=False),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('result', sa.String(16), nullable=False),
        sa.Column('reason', sa.String(64), nullable=True),
        sa.Column('request_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('request_id', name='uq_audit_event_request_id'),
    )


def downgrade() -> None:
    op.drop_table('audit_event')
    op.drop_index('ix_provider_assignment_provider_patient', table_name='provider_assignment')
    op.drop_table('provider_assignment')
    op.drop_table('app_user')
