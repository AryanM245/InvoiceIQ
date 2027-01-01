"""A grouping proposal never supplies or modifies a printed PO reference."""
from typing import Literal
from uuid import UUID
from pydantic import Field
from sqlalchemy import func
from .db.v2 import sets
from .db import v1 as m
from .repository import Conflict
from .schemas import Command, Intake, Match
from .services import match
from .reconciliation.rules import normalize, identity, num
from .reconciliation.matching import parties, specs


class Slot(Command):
    token: UUID
    kind: Literal['purchase_order','gst_invoice','grn','unknown']
    key: str | None = None
    revision: int | None = None
    body: Intake | None = None
    checked: bool = False


class Draft(Command):
    id: UUID
    version: int = Field(ge=0)
    step: int = Field(ge=0,le=3)
    guided: bool
    mode: Literal[2,3]
    slots: list[Slot] = Field(max_length=100)
    submit: bool = False


def list_sets(db):
    db.require('reviewer')
    return [row.content for row in db.db.execute(db.query(sets).order_by(sets.c.updated_at.desc()))]


def validate_group(rows, guided):
    orders=[x for x in rows if x['document']['type']=='purchase_order']
    if guided and (len(orders)!=1 or len(rows)<2):
        raise Conflict('Set needs one order and an invoice or receipt')
    if not guided:
        return
    po=orders[0]
    for row in rows:
        ref=normalize(row['document']['po_number'])
        if (ref and ref!=normalize(po['document']['po_number'])) or parties(row)!=parties(po):
            raise Conflict('Supplier, buyer or printed PO mismatch')


def save_set(db,cmd,*,project=False):
    db.require('reviewer')
    old=db.one(sets,id=cmd.id)
    if old and old['content'].get('name') and not project:
        raise Conflict('Open this record in My Projects')
    if (old['version'] if old else 0)!=cmd.version:
        raise Conflict('Stale intake set')
    current=db.current()
    content=cmd.model_dump(mode='json',exclude={'submit'})
    content.update(version=cmd.version+1,status='submitted' if cmd.submit else 'draft')
    if len({x.token for x in cmd.slots})!=len(cmd.slots):
        raise Conflict('Repeated slot')
    runs={}
    rows=[]
    keys=set()
    known={identity(x.payload['values']) for x in current.values()
           if x.payload['values']['document']['type']=='gst_invoice'}
    for slot,out in zip(cmd.slots,content['slots']):
        if slot.body:
            fields=slot.body.values
            header=fields.get('document')
            if (not isinstance(header,dict) or header.get('type') not in ('purchase_order','gst_invoice','grn')
                    or not isinstance(fields.get('lines'),list)
                    or not all(isinstance(line,dict) for line in fields['lines'])
                    or not all(isinstance(fields.get(k),dict) for k in ('vendor','buyer','financial'))
                    or any(v is not None and not isinstance(v,str) for v in (
                        header.get('number'),header.get('po_number'),header.get('date'),
                        fields['vendor'].get('legal_name'),fields['vendor'].get('gstin'),
                        fields['buyer'].get('gstin'),fields['financial'].get('grand_total')))):
                raise Conflict('Invalid structured attachment')
        if slot.body and slot.key:
            raise Conflict('Ambiguous slot')
        if slot.key and slot.key not in current:
            raise Conflict('Unknown workspace record')
        if not cmd.submit:
            continue
        if not slot.checked or slot.kind=='unknown' or not (slot.key or slot.body):
            raise Conflict('Unverified attachment')
        if slot.body:
            key=slot.body.external_id
            fields=slot.body.values
            if key in current or slot.body.expected_version:
                raise Conflict('Select existing record instead')
            if slot.kind=='gst_invoice':
                label=identity(fields)
                if label[-1] and label in known:
                    raise Conflict('Repeated invoice identity')
                known.add(label)
            db.intake(slot.body)
            out.update(key=key,revision=1,body=None)
        else:
            key=slot.key
            row=current[key]
            fields=row.payload['values']
            if slot.revision!=row.version:
                raise Conflict('Review current document version')
        if fields['document']['type']!=slot.kind or key in keys:
            raise Conflict('Wrong type or duplicate')
        keys.add(key)
        rows.append(fields)
    if cmd.submit:
        if not rows:
            raise Conflict('Empty intake')
        validate_group(rows,cmd.guided)
        settings=db.db.execute(db.query(m.policy).order_by(m.policy.c.version.desc())).first().rules
        current=db.current()
        for item in content['slots']:
            key=item['key']
            if item['kind']!='gst_invoice' or db.one(m.decision,document_id=current[key].id):
                continue
            mode=max(cmd.mode,settings['minimum_mode'],settings.get('minimum_by_bill',{}).get(key,2))
            outcome=match(db,Match(external_id=key,mode=mode))
            if project:
                runs[key]=str(outcome['run_id'])
    if project:
        content['runs']=runs
    if old:
        db.update(sets,cmd.id,content=content,version=content['version'],updated_at=func.now())
    else:
        db.insert(sets,id=cmd.id,author_id=db.actor,content=content,version=1)
    db.event('intake.'+content['status'],None,set_id=str(cmd.id),version=content['version'])
    return content


def order_details(db,key):
    current=db.current()
    if key not in current or current[key].payload['values']['document']['type']!='purchase_order':
        raise ValueError('Unknown order')
    po=current[key].payload['values']
    number=normalize(po['document']['po_number'])
    related={uid:r for uid,r in current.items() if normalize(r.payload['values']['document']['po_number'])==number}
    identifiers={row.id:uid for uid,row in related.items()}
    events=db.query(m.audit).where(m.audit.c.document_id.in_(identifiers.keys())).order_by(m.audit.c.created_at.desc())
    history=[dict(key=identifiers[e.document_id],action=e.action,at=e.created_at,detail=e.detail) for e in db.db.execute(events)]
    amounts=[]
    warnings=[]
    for line in po['lines']:
        ref=line['po_line_reference']
        ordered=num(line['ordered_quantity'])
        accepted=0
        received=0
        for uid,r in related.items():
            doc=r.payload['values']
            if doc['document']['type']!='grn':
                continue
            for row in doc['lines']:
                if row['po_line_reference']!=ref:
                    continue
                qty=num(row['accepted_quantity'])
                if (parties(doc)!=parties(po) or r.payload['uncertain'] or specs(row)!=specs(line)
                    or row['uom']!=line['uom'] or row['product_name']!=line['product_name']
                    or qty<0 or num(row['rejected_quantity'])<0
                    or qty+num(row['rejected_quantity'])!=num(row['received_quantity'])
                    or doc['document']['date']<po['document']['date']):
                    warnings.append(uid)
                    continue
                accepted+=qty
                received+=num(row['received_quantity'])
        lid=db.line('purchase_order',current[key].rev,po_line=ref)
        used=sum(a.quantity for a in db.db.execute(db.query(m.allocation,po_line_id=lid)))
        amounts.append(dict(item=line['product_name'],unit=line['uom'],ordered=str(ordered),
            received=str(received),accepted=str(accepted),used=str(used),two=str(max(0,ordered-used)),
            three=str(max(0,min(accepted,ordered)-used))))
    return dict(lines=amounts,history=history,excluded=sorted(set(warnings)))
