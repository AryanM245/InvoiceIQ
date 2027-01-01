"""Extend a copy so migration 0001 stays immutable."""
from sqlalchemy import MetaData, Table, Column, Integer, Uuid, ForeignKey, ForeignKeyConstraint, JSON, DateTime, func
from . import v1

metadata = MetaData()
for table in v1.metadata.sorted_tables:
    table.to_metadata(metadata)

sets = Table('intake_set', metadata,
    Column('id', Uuid, primary_key=True),
    Column('workspace_id', Uuid, ForeignKey('workspace.id'), nullable=False, index=True),
    Column('author_id', Uuid, nullable=False),
    Column('version', Integer, nullable=False),
    Column('content', JSON, nullable=False),
    Column('updated_at', DateTime(timezone=True), server_default=func.now(), nullable=False),
    ForeignKeyConstraint(['workspace_id','author_id'],['membership.workspace_id','membership.id']))
