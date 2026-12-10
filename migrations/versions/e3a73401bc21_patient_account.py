"""Link a portal identity to one patient record."""
import sqlalchemy as sa
from alembic import op

revision = 'e3a73401bc21'
down_revision = '7d240c597a31'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'patient_account',
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('app_user.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('patient_id', sa.Uuid(), sa.ForeignKey('patient.id', ondelete='RESTRICT'), nullable=False, unique=True),
    )


def downgrade():
    op.drop_table('patient_account')
