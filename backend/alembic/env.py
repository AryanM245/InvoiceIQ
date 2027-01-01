import os
from alembic import context
from sqlalchemy import create_engine
from app.db.v4 import metadata

url=os.environ.get('DATABASE_URL')
if context.is_offline_mode():
    context.configure(url=url,target_metadata=metadata,literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get('connection') is not None:
    context.configure(connection=context.config.attributes['connection'],target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine=create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection,target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
