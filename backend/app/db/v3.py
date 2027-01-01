from sqlalchemy import (MetaData,Table,Column,String,Integer,JSON,Uuid,DateTime,
                        ForeignKeyConstraint,UniqueConstraint,Index,func)
from . import v2
from .v1 import key
metadata=MetaData()
for table in v2.metadata.sorted_tables:
    table.to_metadata(metadata)
sets=metadata.tables['intake_set']
scope=Index('uq_project_scope',sets.c.workspace_id,sets.c.id,unique=True)
files=Table('project_file',metadata,key(),
    Column('workspace_id',Uuid,nullable=False),Column('project_id',Uuid,nullable=False),
    Column('author_id',Uuid,nullable=False),Column('name',String,nullable=False),
    Column('ext',String,nullable=False),Column('size',Integer,nullable=False),
    Column('sha256',String(64),nullable=False),Column('hint',String,nullable=False),
    Column('status',String,nullable=False,index=True),Column('lease',Integer),
    Column('attempt',Integer,nullable=False,default=0),Column('result',JSON),
    Column('error',String),Column('created_at',DateTime(timezone=True),server_default=func.now(),nullable=False),
    ForeignKeyConstraint(['workspace_id','project_id'],['intake_set.workspace_id','intake_set.id']),
    ForeignKeyConstraint(['workspace_id','author_id'],['membership.workspace_id','membership.id']),
    UniqueConstraint('workspace_id','sha256'))

