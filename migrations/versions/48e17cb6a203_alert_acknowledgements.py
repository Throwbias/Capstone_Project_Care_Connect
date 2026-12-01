"""Add acknowledgement metadata to adherence alerts."""

from alembic import op
import sqlalchemy as sa


revision = '48e17cb6a203'
down_revision = '2fe9be702d14'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('adherence_alert', sa.Column('acknowledged_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('adherence_alert', sa.Column('acknowledged_by', sa.Uuid(), nullable=True))


def downgrade():
    op.drop_column('adherence_alert', 'acknowledged_by')
    op.drop_column('adherence_alert', 'acknowledged_at')
