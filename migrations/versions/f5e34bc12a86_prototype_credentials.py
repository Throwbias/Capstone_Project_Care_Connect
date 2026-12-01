"""Store opt-in synthetic prototype credentials.

Revision ID: f5e34bc12a86
Revises: 61ee95b62f4a
"""

from alembic import op
import sqlalchemy as sa

revision = 'f5e34bc12a86'
down_revision = '61ee95b62f4a'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'prototype_credential',
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('username', sa.String(length=100), nullable=False),
        sa.Column('password_salt', sa.LargeBinary(), nullable=False),
        sa.Column('password_digest', sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['app_user.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('user_id'),
        sa.UniqueConstraint('username', name='uq_prototype_credential_username'),
        sa.CheckConstraint('length(trim(username)) BETWEEN 1 AND 100', name='ck_prototype_credential_username'),
        sa.CheckConstraint('length(password_salt) = 16', name='ck_prototype_credential_salt'),
        sa.CheckConstraint('length(password_digest) = 32', name='ck_prototype_credential_digest'),
    )


def downgrade():
    op.drop_table('prototype_credential')
