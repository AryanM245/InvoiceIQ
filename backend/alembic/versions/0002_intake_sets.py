"""Add resumable intake sets without touching existing documents."""
from alembic import op
from app.db.v2 import sets

revision = '0002'
down_revision = '0001'
branch_labels = depends_on = None


def upgrade():
    sets.create(op.get_bind())


def downgrade():
    sets.drop(op.get_bind())
