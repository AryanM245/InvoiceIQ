"""Workspace read model. All financial values sent as decimal strings."""
from collections import defaultdict
from decimal import localcontext
from pydantic import BaseModel
from sqlalchemy import select
from .db import v1 as m
from .repository import digest
from .reconciliation.rules import num, money, ZERO, normalize


class Record(BaseModel):
    key:str
    minimum_mode:int
    version:int
    kind:str
    values:dict
    uncertain:list[str]
    status:str
    review:dict|None
    consumed:dict


class WorkspacePage(BaseModel):
    workspace:str
    role:str
    minimum_mode:int
    total:int
    summary:dict
    records:list[Record]


def explain(result,docs,uid,rules):
    if 'po_id' not in result or 'computed' not in result:
        return
    bill=docs[uid]['values']
    po=docs[result['po_id']]['values']
    base={row['po_line_reference']:row for row in po['lines']}
    compared=[]
    with localcontext() as ctx:
        ctx.prec=64
        for link in result['mappings']:
            row=bill['lines'][link['line']]
            ref=link['ref']
            item=base[ref]
            compared.append(dict(**link,invoice=row,order=item,
                                 price_delta=str(num(row['unit_price'])-num(item['unit_price']))))
        result['comparison']=compared
        if not result['balances'] or len(compared)!=len(bill['lines']):
            return
        expected=ZERO
        for ref,balance in result['balances'].items():
            item=base[ref]
            received=sum((num(line['received_quantity']) for d in docs.values()
                if d['values']['document']['type']=='grn' and not d['uncertain']
                and normalize(d['values']['document']['po_number'])==normalize(po['document']['po_number'])
                and all(d['values'][p]['gstin']==po[p]['gstin'] for p in ['vendor','buyer'])
                and po['document']['date']<=d['values']['document']['date']<=bill['document']['date']
                for line in d['values']['lines'] if line['po_line_reference']==ref),ZERO)
            balance['received']=str(received)
            billed=num(balance['billed'])
            available=num(balance['eligible'])
            balance['quantity_delta']=str(billed-available)
            gross=money(max(ZERO,min(billed,available))*num(item['unit_price']))
            net=gross-money(gross*num(item['discount_rate'])/100)
            expected+=net+money(net*num(rules['igst'])/100)
        if not set(result['findings']) & {'UOM','MISSING_GRN','INVALID_RECEIPT','INCOMPLETE','INVALID_HISTORY'}:
            result['contract_total']=str(expected)
            result['impact']=str(num(bill['financial']['grand_total'])-expected)


def audit_rows(db,offset,limit):
    roles={r.id:r.role for r in db.db.execute(db.query(m.membership))}
    keys={d.id:d.external_id for d in db.db.execute(db.query(m.document))}
    events=db.query(m.audit).order_by(m.audit.c.created_at.desc(),m.audit.c.id.desc()).offset(offset).limit(limit)
    return [dict(**row,role=roles[row['actor_id']],external_id=keys.get(row['document_id']))
            for row in db.db.execute(events).mappings()]


def records(db,offset=0,limit=50,kind='',q=''):
    from .services import VERSION
    current=db.current()
    rules=db.db.execute(db.query(m.policy).order_by(m.policy.c.version.desc())).mappings().first()
    decisions={r.document_id:r for r in db.db.execute(db.query(m.decision))}
    history=sorted(k for k,v in current.items() if v.id in decisions and decisions[v.id].action=='approve')
    rejected=sorted(str(k) for k,v in decisions.items() if v.action=='reject')
    snapshots={mode:digest([VERSION,mode,rules['id'],{k:v.rev for k,v in current.items()},history,rejected])
               for mode in (2,3)}
    reviews={}
    inv=m.headers['invoice']
    stmt=select(inv.c.revision_id,m.run.c.mode,m.run.c.id,m.run.c.result,m.run.c.snapshot,
                m.case.c.id.label('case_id'),m.case.c.status).select_from(m.run).join(
                    inv,inv.c.id==m.run.c.invoice_id).join(m.case,m.case.c.run_id==m.run.c.id).where(
                    m.run.c.workspace_id==db.wid,inv.c.workspace_id==db.wid,m.case.c.workspace_id==db.wid,
                    m.case.c.status!='superseded')
    for r in db.db.execute(stmt):
        reviews[r.revision_id]=dict(case_id=str(r.case_id),run_id=str(r.id),mode=r.mode,
            result=r.result,stale=r.status in ('ready','hold') and r.snapshot!=snapshots[r.mode])
    consumed=defaultdict(lambda:defaultdict(lambda:ZERO))
    for role in ('purchase_order','receipt'):
        line=m.lines[role]
        header=m.headers[role]
        target=m.allocation.c.po_line_id if role=='purchase_order' else m.allocation.c.receipt_line_id
        stmt=select(header.c.revision_id,line.c.po_line,m.allocation.c.quantity).select_from(
            m.allocation).join(line,line.c.id==target).join(header,header.c.id==line.c.header_id).where(
                m.allocation.c.workspace_id==db.wid,line.c.workspace_id==db.wid,header.c.workspace_id==db.wid)
        for row in db.db.execute(stmt):
            consumed[row.revision_id][row.po_line]+=row.quantity
    items=[]
    invoice_total=ZERO
    counts=defaultdict(int)
    for key,r in sorted(current.items()):
        f=r.payload['values']
        h=f['document']
        rev=reviews.get(r.rev)
        status='unreviewed'
        if r.id in decisions:
            status='approved' if decisions[r.id].action=='approve' else 'rejected'
        elif rev:
            status='stale' if rev['stale'] else rev['result']['decision']
        if h['type']=='gst_invoice':
            counts['invoices']+=1
            total=f['financial']['grand_total']
            if total is not None and h['currency']=='INR':
                invoice_total+=num(total)
        if h['type'] in ('gst_invoice','proforma_invoice'):
            counts[status]+=1
        if kind and h['type']!=kind:
            continue
        if q.casefold() not in ' '.join([key,h['number'] or '',h['po_number'] or '',f['vendor']['legal_name']]).casefold():
            continue
        minimum=max(rules['rules']['minimum_mode'],rules['rules'].get('minimum_by_bill',{}).get(key,2))
        items.append(dict(key=key,minimum_mode=minimum,kind=h['type'],version=r.version,status=status,review=rev,
                          consumed={k:str(v) for k,v in consumed[r.rev].items()},**r.payload))
    name=db.db.scalar(select(m.workspace.c.name).where(m.workspace.c.id==db.wid))
    return dict(workspace=name,role=db.role,minimum_mode=rules['rules']['minimum_mode'],
                summary=dict(**counts,invoice_total=str(invoice_total)),total=len(items),records=items[offset:offset+limit])


