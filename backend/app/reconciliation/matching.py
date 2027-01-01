from collections import defaultdict
from .rules import normalize, num, ZERO


def parties(doc):
    return tuple(normalize(doc[x]['gstin']) for x in ('vendor','buyer'))


def specs(line):
    return {normalize(x['attribute']):normalize(x['value']) for x in line['specifications']}


def rank(bill, orders):
    result=[]
    for uid, doc in orders:
        if parties(doc)!=parties(bill) or doc['document']['date']>bill['document']['date']:
            continue
        features={'item':0,'price':0,'quantity':0}
        for line in bill['lines']:
            for item in doc['lines']:
                if normalize(item['product_name'])==normalize(line['product_name']) and specs(item)==specs(line):
                    features['item']+=45
                    features['price']+=20*int(num(item['unit_price'])==num(line['unit_price']))
                    features['quantity']+=25*int(num(item['quantity'])>=num(line['quantity']))
                    break
        score=10+sum(features.values())//max(1,len(bill['lines']))
        result.append(dict(id=uid,number=doc['document']['po_number'],score=score,features=features))
    return sorted(result,key=lambda c:(-c['score'],c['id']))[:3]


def compare_lines(lines, base, flag, policy):
    totals=defaultdict(lambda:ZERO)
    mappings=[]
    attr_codes={'PACK_SIZE':'PACK_SIZE','THREAD':'THREAD','DRAWING':'DRAWING','MODEL':'MODEL','GRADE':'GRADE'}
    for i,line in enumerate(lines):
        ref=line.get('po_line_reference')
        if not ref:
            possible=[k for k,v in base.items() if normalize(v['product_name'])==normalize(line['product_name'])]
            ref=possible[0] if len(possible)==1 else None
        if ref not in base:
            flag('UNMAPPED',i)
            continue
        po=base[ref]
        qty=num(line['quantity'])
        totals[ref]+=qty
        mappings.append(dict(line=i,ref=ref,quantity=str(qty)))
        for field,code in [('product_name','SPEC'),('uom','UOM'),('hsn_sac','HSN')]:
            if not line[field] or normalize(po[field])!=normalize(line[field]):
                flag(code,i,po[field],line[field])
        for field,code in [('model_number','MODEL'),('item_code','SPEC'),('brand','SPEC'),
                           ('pack_size','PACK_SIZE'),('pack_unit','PACK_SIZE')]:
            if normalize(line.get(field))!=normalize(po.get(field)):
                flag(code,i,po.get(field),line.get(field))
        for field,code in [('unit_price','PRICE'),('discount_rate','DISCOUNT')]:
            tolerance=num(policy['price_tolerance']) if code=='PRICE' else ZERO
            if abs(num(line[field])-num(po[field]))>tolerance:
                flag(code,i,po[field],line[field])
        expected,actual=specs(po),specs(line)
        for key in sorted(set(expected)|set(actual)):
            if not actual.get(key) or expected.get(key)!=actual.get(key):
                flag(attr_codes.get(key,'SPEC'),i,expected.get(key),actual.get(key))
    return totals,mappings


def capacity(base, receipts, previous, mode, totals, mappings, flag):
    used=defaultdict(lambda:ZERO)
    lot_usage=defaultdict(lambda:ZERO)
    unassigned=defaultdict(lambda:ZERO)
    lots=defaultdict(list)
    for doc in previous:
        for line in doc['values']['lines']:
            ref=line['po_line_reference']
            qty=num(line['quantity'])
            if qty<=0 or ref not in base:
                flag('INVALID_HISTORY')
            used[ref]+=qty
            if 'committed' not in doc:
                unassigned[ref]+=qty
        for entry in doc.get('committed',[]):
            if entry['receipt'] is None and mode==3:
                flag('RECEIPT_HISTORY_REQUIRED')
            lot_usage[entry['receipt'],entry['ref']]+=num(entry['quantity'])
    for uid,doc in sorted(receipts,key=lambda x:(x[1]['document']['date'],x[0])):
        for row in doc['lines']:
            ref=row['po_line_reference']
            qty=num(row['accepted_quantity'])
            rejected=num(row['rejected_quantity'])
            if (ref not in base or min(qty,rejected)<0 or qty+rejected!=num(row['received_quantity'])
                    or row['uom']!=base[ref]['uom'] or specs(row)!=specs(base[ref])
                    or row['product_name']!=base[ref]['product_name']):
                flag('INVALID_RECEIPT')
                continue
            lots[ref].append([uid,qty])
    if mode==3:
        for (receipt,ref),qty in lot_usage.items():
            if not any(k==receipt and n>=qty for k,n in lots[ref]):
                flag('INVALID_HISTORY')
    balances={}
    plan=[]
    for ref,qty in totals.items():
        ordered=num(base[ref]['ordered_quantity'])
        if ordered!=num(base[ref]['quantity']) or ordered<=0:
            flag('INVALID_PO')
        accepted=sum((n for _,n in lots[ref]),ZERO)
        eligible=(min(ordered,accepted) if mode==3 else ordered)-used[ref]
        balances[ref]=dict(ordered=str(ordered),accepted=str(accepted),prior=str(used[ref]),
                           eligible=str(eligible),billed=str(qty))
        if mode==3 and not lots[ref]:
            flag('MISSING_GRN')
        elif qty>eligible:
            flag('EXCESS',expected=eligible,actual=qty)
        remaining=unassigned[ref]
        for lot in lots[ref]:
            lot[1]-=lot_usage[lot[0],ref]
            take=min(remaining,lot[1])
            lot[1]-=take
            remaining-=take
    for mapping in mappings:
        if mode==2:
            plan.append(dict(**mapping,receipt=None))
            continue
        need=num(mapping['quantity'])
        for lot in lots[mapping['ref']]:
            take=min(need,lot[1])
            if take>0:
                plan.append({**mapping,'receipt':lot[0],'quantity':str(take)})
                need-=take
                lot[1]-=take
    if sum((num(p['quantity']) for p in plan),ZERO)!=sum(totals.values(),ZERO) and all(
            num(b['eligible'])>=num(b['billed']) for b in balances.values()):
        flag('ALLOCATION')
    return balances,plan
