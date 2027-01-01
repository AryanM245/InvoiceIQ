"""Project metadata lives on the existing, versioned workspace intake set."""
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID
from pydantic import Field, BaseModel, PositiveInt
from sqlalchemy import func
from .db.v2 import sets
from .db.v3 import files
from .extraction.contract import plain
from .db import v1 as m
from .intake_sets import Draft, Slot, save_set, order_details
from .repository import Conflict
from .reconciliation.rules import identity, num
from .core_comparison import compare_project


class Attachment(Slot):
    source: str | None = None
    reason: str | None = Field(default=None,max_length=500)
    filename: str | None = Field(default=None, max_length=255)


class ItemLink(BaseModel):
    invoice: PositiveInt
    line: PositiveInt
    po: int = Field(ge=0,strict=True)


class Project(Draft):
    item_links: list[ItemLink] | None = Field(default=None,max_length=500)
    name: str = Field(min_length=1, max_length=100)
    archived: bool = False
    slots: list[Attachment] = Field(max_length=100)
    comparison_only: bool = False
    grand_margin: Decimal = Field(default=Decimal('0.1'), ge=0, le=100, decimal_places=4)
    item_margin: Decimal = Field(default=Decimal('0.1'), ge=0, le=100, decimal_places=4)


def projects(db):
    result=[]
    uploads={}
    for f in db.db.execute(db.query(files).where(files.c.status!='Removed')):
        uploads.setdefault(f.project_id,[]).append(f)
    for row in db.db.execute(db.query(sets).order_by(sets.c.updated_at.desc())):
        data=row.content
        if data['guided']:
            linked={x.get('source') for x in data['slots']}
            pending=[f for f in uploads.get(row.id,[]) if not f.result]
            waiting=sum(f'{f.id}:{i}' not in linked for f in uploads.get(row.id,[]) for i in range(len(f.result or [])))
            result.append(dict(data,pending=len(pending),waiting=waiting,name=data.get('name') or 'Order '+str(row.id)[:8],
                               updated=row.updated_at.isoformat()))
    return result


def invalidate(db, slots, current):
    for x in slots:
        row=current.get(x.get('key'))
        if row and x['kind']=='gst_invoice':
            runs=db.query(m.run,invoice_id=db.header('invoice',row.rev)).with_only_columns(m.run.c.id)
            db.db.execute(m.case.update().where(m.case.c.workspace_id==db.wid,
                m.case.c.run_id.in_(runs),m.case.c.status.in_(['ready','hold'])).values(status='superseded'))


def comparison(db, slots, runs):
    order=next(x for x in slots if x['kind']=='purchase_order')
    current=db.current()
    summary=order_details(db,order['key'])
    lines=current[order['key']].payload['values']['lines']
    billed={}
    for x in slots:
        if x['kind']!='gst_invoice':
            continue
        bill=current[x['key']]
        if db.one(m.decision,document_id=bill.id):
            continue
        run=db.one(m.run,id=UUID(runs[x['key']]))
        for mapping in run['result']['mappings']:
            ref=mapping['ref']
            billed[ref]=billed.get(ref,Decimal(0))+num(mapping['quantity'])
    for item,line in zip(summary['lines'],lines):
        q=billed.get(line['po_line_reference'],Decimal(0))
        item.update(pending=str(q),cumulative=str(num(item['used'])+q))
    return summary['lines']


def store_project(db,cmd):
    db.require('reviewer')
    record=db.one(sets,id=cmd.id)
    old=record['content'] if record else {}
    if not cmd.guided or (record and not old['guided']) or cmd.version!=old.get('version',0):
        raise Conflict('Refresh projects before editing')
    if len({x.token for x in cmd.slots})!=len(cmd.slots):
        raise Conflict('Duplicate attachment identifier')
    if sum(x.kind=='purchase_order' for x in cmd.slots)>1:
        raise Conflict('Choose one order per project')
    if cmd.submit and (cmd.archived or not any(x.kind=='gst_invoice' for x in cmd.slots)):
        raise Conflict('An active project needs an invoice to reconcile')
    core=cmd.submit and cmd.comparison_only
    if core and (not any(x.kind=='purchase_order' for x in cmd.slots) or any(not x.checked for x in cmd.slots if x.kind!='unknown')):
        raise Conflict('Verify the purchase order and every financial document first')
    observed=[]
    uploaded={}
    for f in db.db.execute(db.query(files,project_id=cmd.id)):
        if f.status=='Removed':
            continue
        if cmd.submit and not f.result:
            raise Conflict('Process or remove pending files')
        for n,part in enumerate(f.result or []):
            uploaded[f'{f.id}:{n}']=part
    attached=[x.source for x in cmd.slots if x.source]
    if len(set(attached))!=len(attached) or not set(attached)<=uploaded.keys():
        raise Conflict('Invalid file reference')
    if cmd.submit and (set(attached)!=set(uploaded) or any(x.source and not x.checked for x in cmd.slots)):
        raise Conflict('Review all extracted documents')
    previous={x['token']:x for x in old.get('slots',[])}
    current=db.current()
    claimed={x.get('key') or (x.get('body') or {}).get('external_id')
             for row in db.db.execute(db.query(sets).where(sets.c.id!=cmd.id))
             if row.content.get('name')
             for x in row.content['slots'] if x['kind']=='gst_invoice'}
    originals=dict(old.get('originals',{}))
    activity=list(old.get('activity',[]))
    now=datetime.now(timezone.utc).isoformat()
    changes=[]
    slots=[]
    for x in cmd.slots:
        token=str(x.token)
        prior=previous.get(token,{})
        if x.source:
            part=uploaded[x.source]
            if part['kind'] not in ('unknown',x.kind) and x.kind!='unknown':
                raise Conflict('Incompatible extracted document type')
            if x.kind=='unknown' and part['kind'] in ('purchase_order','gst_invoice','grn'):
                raise Conflict('Review this financial document')
            originals.setdefault(token,plain(part['fields']))
            if prior and prior.get('source')!=x.source:
                raise Conflict('Source changed')
        row=current.get(x.key)
        key=x.key or (x.body.external_id if x.body else None)
        if key and x.kind=='gst_invoice' and key in claimed:
            raise Conflict('Invoice already attached to another project')
        if x.body and not isinstance(x.body.values.get('document'),dict):
            raise Conflict('Document header required')
        if x.key and (not row or row.payload['values']['document']['type']!=x.kind):
            raise Conflict('Unknown or incompatible project document')
        if row and x.revision!=row.version and (cmd.submit or x.checked and not prior):
            raise Conflict('Document changed. Refresh and select its current revision.')
        if not row and not x.body and x.checked and not (x.source and x.kind=='unknown'):
            raise Conflict('Pending extraction')
        if x.kind=='unknown':
            if x.body or row or not x.filename:
                raise Conflict('Supporting files are reference-only')
            continue
        if x.body and x.body.values.get('document',{}).get('type')!=x.kind:
            raise Conflict('Check the selected document type')
        source=x.body.values if x.body else row.payload['values'] if row else None
        if core:
            if not source:
                raise Conflict('Pending extraction')
            observed.append((x.kind,x.filename or key or token,source))
        if source:
            originals.setdefault(token,row.payload['values'] if row else source)
            before=(prior.get('body') or {}).get('values') or (row.payload['values'] if row else originals[token])
            if before!=source:
                changes.append(dict(token=token,before=before,after=source,reason=x.reason))
        slot=Slot(**x.model_dump(exclude={'filename','source','reason'}))
        if row and x.body:
            if x.body.external_id!=x.key or x.body.expected_version!=x.revision:
                raise Conflict('Revision mismatch')
            if cmd.submit and not core:
                if x.kind=='gst_invoice' and any(k!=x.key and r.payload['values']['document']['type']=='gst_invoice'
                        and identity(r.payload['values'])==identity(source) for k,r in current.items()):
                    raise Conflict('Repeated invoice identity')
                result=db.intake(x.body)
                slot.body=None
                slot.revision=result['version']
            else:
                slot.key=None  # Validate the staged payload without changing the ledger.
        slots.append(slot)
    incoming=cmd.model_dump(mode='json')['slots']
    # Earlier guided sets have no filename field. Opening one must not retire its review.
    prior_slots=[{'filename':None,'source':None,'reason':None,**x} for x in old.get('slots',[])]
    changed=incoming!=prior_slots or old.get('mode')!=cmd.mode
    if old.get('archived') and (changed or cmd.submit):
        raise Conflict('Restore this project first')
    if changed and old:
        invalidate(db,old['slots'],current)
    if changed and any(x.key and x.body for x in cmd.slots):
        invalidate(db,incoming,current)
    base=Draft(id=cmd.id,version=cmd.version,step=cmd.step,guided=True,mode=cmd.mode,
               submit=cmd.submit and not core,slots=slots)
    saved=save_set(db,base,project=True)
    if core:
        order=next(v for kind,_,v in observed if kind=='purchase_order')
        previous_links=(old.get('core_report') or {}).get('links',[])
        links=[] if changed else previous_links
        if cmd.item_links is not None:
            if changed or not old.get('core_report') or old.get('status')!='submitted':
                raise Conflict('Reconcile the current documents before applying item links.')
            links=[v.model_dump() for v in cmd.item_links]
        try:
            saved['core_report']=compare_project(order,[(key,v) for kind,key,v in observed if kind=='gst_invoice'],links,cmd.grand_margin,cmd.item_margin)
        except ValueError:
            raise Conflict('Item links are stale or invalid. Refresh and retry.')
        saved['status']='submitted'
    elif cmd.submit:
        committed={x['token']:x for x in saved['slots']}
        for x in incoming:
            x.update(committed.get(x['token'],{}))
        saved['summary']=comparison(db,incoming,saved['runs'])
    elif not changed:
        for key in ('runs','summary','status','core_report'):
            if key in old:
                saved[key]=old[key]
    action=('Created' if not old else 'Archived' if cmd.archived and not old.get('archived')
            else 'Restored' if old.get('archived') and not cmd.archived else 'Reconciled' if cmd.submit
            else 'Renamed' if cmd.name!=old.get('name') else 'Corrected' if changes
            else 'Verified' if any(x.checked and not previous.get(str(x.token),{}).get('checked') for x in cmd.slots)
            else 'Saved')
    event=dict(at=now,action=action,actor=str(db.actor),name=cmd.name,changes=changes,
               runs=saved['runs'] if cmd.submit else {},version=saved['version'])
    if core:
        event['core_report']=saved['core_report']
    activity.append(event)
    db.event('project.'+action.lower(),None,project=str(cmd.id),**{k:v for k,v in event.items() if k!='action'})
    saved.update(name=cmd.name,archived=cmd.archived,updated=now,slots=incoming,
                 originals=originals,activity=activity)
    db.update(sets,cmd.id,content=saved,updated_at=func.now())
    return saved

