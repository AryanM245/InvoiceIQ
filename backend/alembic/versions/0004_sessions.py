from alembic import op
from app.db.v4 import accounts,sessions,heartbeat
revision='0004'
down_revision='0003'
branch_labels=None
depends_on=None

def upgrade():
    for table in (accounts,sessions,heartbeat):
        table.create(op.get_bind())

def downgrade():
    for table in (sessions,accounts,heartbeat):
        table.drop(op.get_bind())

