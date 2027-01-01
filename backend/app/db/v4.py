from sqlalchemy import MetaData, Table, Column, String, Uuid, Integer, ForeignKey
from . import v3
from .v1 import key

metadata=MetaData()
for table in v3.metadata.sorted_tables:
    table.to_metadata(metadata)

accounts=Table('login_account',metadata,key(),
    Column('username',String(100),nullable=False,unique=True),
    Column('password_hash',String,nullable=False),
    Column('member',Uuid,ForeignKey('membership.id'),nullable=False,unique=True),
    Column('failures',Integer,nullable=False,default=0),
    Column('locked_until',Integer,nullable=False,default=0))
sessions=Table('login_session',metadata,key(),
    Column('account',Uuid,ForeignKey('login_account.id'),nullable=False,index=True),
    Column('fingerprint',String(64),unique=True,nullable=False),
    Column('expires',Integer,nullable=False),Column('idle',Integer,nullable=False))
heartbeat=Table('worker_health',metadata,Column('id',String,primary_key=True),
    Column('seen',Integer,nullable=False))

