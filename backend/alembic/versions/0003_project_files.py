from alembic import op
from app.db.v3 import files,scope
revision='0003'
down_revision='0002'
branch_labels=depends_on=None

def upgrade():
    scope.create(op.get_bind())
    files.create(op.get_bind())

def downgrade():
    files.drop(op.get_bind())
    scope.drop(op.get_bind())

