from sqlalchemy import select
from collections import defaultdict
from .db import v1 as m
from .repository import Conflict, digest
from .reconciliation import reconcile
from .reconciliation.rules import identity, num

VERSION='deterministic-1.1'


def calculate(ledger,uid,mode):
    current=ledger.current()
    if uid not in current or current[uid].payload['values']['document']['type'] not in ['gst_invoice','proforma_invoice']:
        raise ValueError('Unknown bill')
    approved=ledger.approved()
    rules=ledger.db.execute(ledger.query(m.policy).order_by(m.policy.c.version.desc())).mappings().first()
    if mode<max(rules['rules']['minimum_mode'],rules['rules'].get('minimum_by_bill',{}).get(uid,2)):
        raise Conflict('Mode below workspace minimum')
    rejected=set(ledger.db.scalars(ledger.query(m.decision,action='reject').with_only_columns(m.decision.c.document_id)))
    docs={k:dict(v.payload) for k,v in current.items() if v.id not in rejected}
    if uid not in docs:
        raise Conflict('Already rejected')
    history=sorted(k for k,v in current.items() if v.id in approved)
    for key in history:
        decision=ledger.one(m.decision,document_id=current[key].id)
        entries=[]
        allocated=defaultdict(int)
        for row in ledger.db.execute(ledger.query(m.allocation,decision_id=decision['id'])).mappings():
            line=ledger.one(m.lines['invoice'],id=row['invoice_line_id'])
            allocated[line['position']]+=row['quantity']
            receipt=None
            if row['receipt_line_id']:
                receipt_line=ledger.one(m.lines['receipt'],id=row['receipt_line_id'])
                header=ledger.one(m.headers['receipt'],id=receipt_line['header_id'])
                rev=ledger.one(m.revision,id=header['revision_id'])
                receipt=ledger.one(m.document,id=rev['document_id'])['external_id']
            entries.append(dict(ref=line['po_line'],quantity=row['quantity'],receipt=receipt))
        if any(allocated[i]!=num(line['quantity']) for i,line in enumerate(docs[key]['values']['lines'])):
            raise Conflict('Allocation history mismatch')
        docs[key]['committed']=entries
    result=reconcile(docs,history,uid,mode,rules['rules'])
    from .views import explain
    explain(result,docs,uid,rules['rules'])
    snapshot=digest([VERSION,mode,rules['id'],{k:v.rev for k,v in current.items()},history,sorted(map(str,rejected))])
    return result,current,rules,snapshot


def match(ledger,cmd):
    ledger.require('reviewer')
    uid=cmd.external_id
    result,current,rules,snapshot=calculate(ledger,uid,cmd.mode)
    bill=current[uid]
    if ledger.one(m.decision,document_id=bill.id):
        raise Conflict('Already decided')
    runs=ledger.query(m.run,invoice_id=ledger.header('invoice',bill.rev)).with_only_columns(m.run.c.id)
    ledger.db.execute(m.case.update().where(m.case.c.workspace_id==ledger.wid,
                      m.case.c.run_id.in_(runs),m.case.c.status.in_(['ready','hold'])).values(status='superseded'))
    rid=ledger.insert(m.run,invoice_id=ledger.header('invoice',bill.rev),mode=cmd.mode,engine=VERSION,
                      result=result,policy_id=rules['id'],snapshot=snapshot)
    for row in current.values():
        ledger.insert(m.run_input,run_id=rid,revision_id=row.rev)
    for c in result['candidates']:
        ledger.insert(m.candidate,run_id=rid,po_id=ledger.header('purchase_order',current[c['id']].rev),
                      score=c['score'],features=c['features'])
    for line in result['mappings']:
        ledger.insert(m.mapping,run_id=rid,quantity=num(line['quantity']),
                      invoice_line_id=ledger.line('invoice',bill.rev,position=line['line']),
                      po_line_id=ledger.line('purchase_order',current[result['po_id']].rev,po_line=line['ref']))
    for detail in result['details']:
        fid=ledger.insert(m.finding,run_id=rid,code=detail['code'],detail=detail)
        ledger.insert(m.exception,finding_id=fid,owner_id=ledger.actor,status='open')
    cid=ledger.insert(m.case,run_id=rid,reviewer_id=ledger.actor,status=result['decision'])
    ledger.event('match',bill.id,case_id=str(cid),run_id=str(rid))
    return dict(run_id=rid,case_id=cid,result=result)


def decide(ledger,cmd):
    ledger.require('approver')
    existing=ledger.one(m.decision,request_key=cmd.request_key)
    if existing:
        if (existing['case_id'],existing['action'],existing['reason'],existing['approver_id'])!=(
                cmd.case_id,cmd.action,cmd.reason,ledger.actor):
            raise Conflict('Request key reused')
        return dict(decision_id=existing['id'],action=existing['action'])
    case=ledger.one(m.case,id=cmd.case_id)
    if not case or case['status'] not in ('ready','hold') or case['reviewer_id']==ledger.actor:
        raise Conflict('Unavailable review')
    run=ledger.one(m.run,id=case['run_id'])
    invoice=ledger.one(m.headers['invoice'],id=run['invoice_id'])
    revision=ledger.one(m.revision,id=invoice['revision_id'])
    doc=ledger.one(m.document,id=revision['document_id'])
    result,current,_,snapshot=calculate(ledger,doc['external_id'],run['mode'])
    if run['snapshot']!=snapshot or result!=run['result'] or ledger.one(m.decision,document_id=doc['id']):
        raise Conflict('Stale review. Reconcile again.')
    claim=None
    if cmd.action=='approve':
        if result['decision']!='ready' or not result['allocations']:
            raise Conflict('Resolve blocking findings')
        claim=digest(identity(revision['payload']['values']))
    did=ledger.insert(m.decision,case_id=cmd.case_id,document_id=doc['id'],approver_id=ledger.actor,
                      action=cmd.action,reason=cmd.reason,request_key=cmd.request_key,claim=claim)
    if claim:
        for a in result['allocations']:
            receipt=None
            if a['receipt']:
                receipt=ledger.line('receipt',current[a['receipt']].rev,po_line=a['ref'])
            ledger.insert(m.allocation,decision_id=did,quantity=num(a['quantity']),
                          invoice_line_id=ledger.line('invoice',revision['id'],position=a['line']),
                          po_line_id=ledger.line('purchase_order',current[result['po_id']].rev,po_line=a['ref']),
                          receipt_line_id=receipt)
    ledger.update(m.case,cmd.case_id,status=cmd.action)
    ledger.event(cmd.action,doc['id'],decision_id=str(did),reason=cmd.reason)
    return dict(decision_id=did,action=cmd.action)
