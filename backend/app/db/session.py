import os
from functools import lru_cache
from sqlalchemy import create_engine, event


def database(url, **options):
    engine=create_engine(url,**options)
    if engine.dialect.name=='sqlite':
        @event.listens_for(engine,'connect')
        def enable_foreign_keys(conn,_):
            conn.execute('PRAGMA foreign_keys=ON')
    return engine


@lru_cache
def configured():
    return database(os.environ['DATABASE_URL'],pool_pre_ping=True)
