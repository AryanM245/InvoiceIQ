"""Pure reconciliation. Only observed fields, verified history and policy enter here."""
import re
from decimal import Decimal, localcontext, DecimalException
from datetime import date
from .matching import parties, rank, compare_lines, capacity
from .rules import validate_amounts, identity, normalize

DEFAULT={'price_tolerance':'0','round_tolerance':'0','igst':'18'}


def reconcile(documents, approved, uid, mode, policy=None):
    result=dict(match_po=None,findings=[],details=[],candidates=[],mappings=[],balances={},allocations=[])
    def flag(code,line=None,expected=None,actual=None):
        if code not in result['findings']:
            result['findings'].append(code)
        difference=None
        if code in {'PRICE','EXCESS','GST','LINE_TOTAL','FREIGHT','PACKING','DISCOUNT','ROUNDING',
                    'TAXABLE','SUBTOTAL','GRAND_TOTAL','TOTAL','TAXABLE_TOTAL'} and all(
                re.fullmatch(r'-?\d{1,32}(?:\.\d{1,20})?',str(v)) for v in (actual,expected)):
            difference=format(Decimal(str(actual))-Decimal(str(expected)),'f')
        result['details'].append(dict(code=code,difference=difference,line=line,expected=None if expected is None else str(expected),
                                      actual=None if actual is None else str(actual)))
    try:
        with localcontext() as ctx:
            ctx.prec=64
            _run(documents,approved,uid,mode,{**DEFAULT,**(policy or {})},result,flag)
    except (ValueError,KeyError,TypeError,IndexError,AttributeError,DecimalException):
        flag('INCOMPLETE')
    held=bool(result['findings'])
    if held:
        result['allocations']=[]
    result.update(decision='hold' if held else 'ready',manual_review=held)
    return result


def _run(documents,approved,uid,mode,policy,out,flag):
    if mode not in (2,3):
        raise ValueError('mode')
    bill=documents[uid]['values']
    h=bill['document']
    if h['type']!='gst_invoice':
        flag('PROFORMA' if h['type']=='proforma_invoice' else 'UNSUPPORTED')
        return
    key=identity(bill)
    if not key[-1]:
        flag('MISSING_NUMBER')
    if normalize(h.get('number'))!=key[-1]:
        flag('IDENTITY')
    if not all(key[:2]):
        flag('IDENTITY')
        return
    if documents[uid]['uncertain']:
        flag('AMBIGUOUS')
    out['computed']=validate_amounts(bill,flag,policy)
    historical=[documents[k]['values'] for k in approved if k!=uid]
    if any(identity(d)==key for d in historical):
        flag('DUPLICATE')
    for k,other in documents.items():
        if k!=uid and k not in approved and other['values']['document']['type']=='gst_invoice':
            if key[-1] and identity(other['values'])==key:
                flag('DUPLICATE')
    orders=[(k,d['values']) for k,d in documents.items() if d['values']['document']['type']=='purchase_order']
    number=normalize(h['po_number'])
    references={normalize(x.get('po_number')) for x in bill['lines'] if x.get('po_number')}
    if (len(references | ({number} if number else set()))>1 or any(c in number for c in ',;|')
            or len(h.get('po_numbers') or [])>1):
        flag('MULTIPLE_PO_MANUAL_REVIEW')
        return
    if not number:
        flag('MISSING_PO')
        out['candidates']=rank(bill,orders)
        if out['candidates'] and out['candidates'][0]['score']>10:
            out['match_po']=out['candidates'][0]['number']
        return
    matches=[(k,d) for k,d in orders if normalize(d['document']['po_number'])==number]
    if len(matches)!=1:
        flag('MISSING_PO')
        return
    po_id,po=matches[0]
    for x,y,code in zip(parties(bill),parties(po),('SUPPLIER','BUYER')):
        if x!=y:
            flag(code)
    if parties(po)!=parties(bill):
        return
    if (date.fromisoformat(po['document']['date'])>date.fromisoformat(h['date'])
            or po['document']['currency']!=h['currency'] or documents[po_id]['uncertain']):
        flag('INVALID_PO')
    out['match_po']=po['document']['po_number']
    out['po_id']=po_id
    base={x['po_line_reference']:x for x in po['lines']}
    if len(base)!=len(po['lines']) or not all(base):
        flag('INVALID_PO')
        return
    totals,mappings=compare_lines(bill['lines'],base,flag,policy)
    out['mappings']=mappings
    def linked(d):
        return normalize(d['document']['po_number'])==number and parties(d)==parties(po)
    previous=[documents[k] for k in approved if k!=uid and linked(documents[k]['values'])]
    receipts=[(k,d['values']) for k,d in documents.items() if d['values']['document']['type']=='grn'
              and linked(d['values']) and not d['uncertain']
              and date.fromisoformat(po['document']['date'])<=date.fromisoformat(d['values']['document']['date'])<=date.fromisoformat(h['date'])]
    out['balances'],out['allocations']=capacity(base,receipts,previous,mode,totals,mappings,flag)
