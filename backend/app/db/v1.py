"""Immutable schema snapshot for migration 0001. Extend via new revisions."""
from uuid import uuid4
from sqlalchemy import (MetaData, Table, Column, String, Uuid, Integer, JSON, DateTime, Date,
                        Numeric, ForeignKey, ForeignKeyConstraint, UniqueConstraint, CheckConstraint, func)

metadata=MetaData()
amount=Numeric(38,8)


def col(name,kind=String,nullable=False):
    return Column(name,kind,nullable=nullable)


def key():
    return Column('id',Uuid,primary_key=True,default=uuid4)


def scoped(name,*fields,refs=None,unique=()):
    columns=[key(),Column('workspace_id',Uuid,ForeignKey('workspace.id'),nullable=False,index=True),
             Column('created_at',DateTime(timezone=True),server_default=func.now(),nullable=False),
             UniqueConstraint('workspace_id','id'),*fields]
    for field,target in (refs or {}).items():
        name_only=field.rstrip('?')
        columns.extend([col(name_only,Uuid,field.endswith('?')),
                        ForeignKeyConstraint(['workspace_id',name_only],
                                             [target+'.workspace_id',target+'.id'])])
    for keys in unique:
        columns.append(UniqueConstraint('workspace_id',*keys.split()))
    return Table(name,metadata,*columns)


workspace=Table('workspace',metadata,key(),col('name'))
user=Table('app_user',metadata,key(),Column('subject',String,unique=True,nullable=False))
membership=scoped('membership',Column('user_id',Uuid,ForeignKey('app_user.id'),nullable=False),
                  col('role'),CheckConstraint("role in ('reviewer','approver','admin')"),unique=['user_id'])
party=scoped('party',col('role'),col('gstin'),col('legal_name'),unique=['role gstin'])
document=scoped('document',col('external_id'),col('kind'),col('version',Integer),unique=['external_id'])
revision=scoped('revision',col('version',Integer),col('payload',JSON),col('digest'),
                refs={'document_id':'document','author_id':'membership'},unique=['document_id version'])
headers={}
lines={}
for typ in ('invoice','purchase_order','receipt'):
    headers[typ]=scoped(typ,col('number',String,True),col('issued',Date),col('po_number',String,True),
                        col('total',amount,True),refs={'revision_id':'revision','vendor_id':'party','buyer_id':'party'},
                        unique=['revision_id'])
    lines[typ]=scoped(typ+'_line',col('position',Integer),col('po_line',String,True),
                      col('quantity',amount),col('uom'),col('unit_price',amount,True),col('detail',JSON),
                      CheckConstraint('quantity >= 0'),refs={'header_id':typ},unique=['header_id position'])
component=scoped('component',col('kind'),col('position',Integer,True),col('amount',amount,True),col('detail',JSON),
                 CheckConstraint("kind in ('tax','charge','discount')"),refs={'revision_id':'revision'})
policy=scoped('matching_policy',col('version',Integer),col('rules',JSON),unique=['version'])
run=scoped('matching_run',col('mode',Integer),col('engine'),col('result',JSON),col('snapshot'),
           CheckConstraint('mode in (2,3)'),refs={'invoice_id':'invoice','policy_id':'matching_policy'})
run_input=scoped('run_input',refs={'run_id':'matching_run','revision_id':'revision'},unique=['run_id revision_id'])
candidate=scoped('candidate_po',col('score',Integer),col('features',JSON),
                 refs={'run_id':'matching_run','po_id':'purchase_order'})
mapping=scoped('line_mapping',col('quantity',amount),
               refs={'run_id':'matching_run','invoice_line_id':'invoice_line','po_line_id':'purchase_order_line'})
finding=scoped('finding',col('code'),col('detail',JSON),refs={'run_id':'matching_run'})
exception=scoped('exception_case',col('status'),refs={'finding_id':'finding','owner_id':'membership'},unique=['finding_id'])
case=scoped('review_case',col('status'),refs={'run_id':'matching_run','reviewer_id':'membership'},unique=['run_id'])
decision=scoped('approval_decision',col('action'),col('reason'),col('request_key'),col('claim',String,True),
                CheckConstraint("action in ('approve','reject')"),
                refs={'case_id':'review_case','document_id':'document','approver_id':'membership'},
                unique=['case_id','request_key','document_id','claim'])
allocation=scoped('allocation',col('quantity',amount),CheckConstraint('quantity>0'),
                  refs={'decision_id':'approval_decision','invoice_line_id':'invoice_line',
                        'po_line_id':'purchase_order_line','receipt_line_id?':'receipt_line'})
audit=scoped('audit_event',col('action'),col('detail',JSON),refs={'actor_id':'membership','document_id?':'document'})
