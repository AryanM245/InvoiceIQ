"""Non-posting project comparison. Missing observed data is never assumed zero."""
from decimal import Decimal, InvalidOperation, localcontext, ROUND_HALF_UP
from .reconciliation.rules import normalize


def number(value):
    try:
        result=Decimal(str(value))
        return result if result.is_finite() and abs(result)<=Decimal('1e32') and result.as_tuple().exponent>=-8 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def text(value):
    return None if value is None else format(value,'f') if isinstance(value,Decimal) else str(value)


def compare_project(order, invoices, links=None, grand_margin=Decimal('0.1'), item_margin=Decimal('0.1')):
    """Compare printed PO references, rates, comparable line amounts and cumulative quantities."""
    with localcontext() as ctx:
        ctx.prec=64
        return _compare(order, invoices, links, grand_margin, item_margin)


def currency(value):
    raw=normalize(value)
    compact=raw.replace('.', '').replace(' ', '')
    if compact in ('INR','RS','₹','RUPEES','INDIANRUPEES','INDIANRUPEE','INR₹','₹INR','RS/-'):
        return 'INR'
    return '' if compact in ('','N/A','UNKNOWN','-') else raw


def item_name(line):
    name=line.get('product_name')
    if normalize(name) in ('','ITEM','UNKNOWN','N/A'):
        return line.get('original_description') or line.get('description') or name
    return name


def unit_key(value):
    key=normalize(value).rstrip('.')
    return {'BOTTLE':'BOTT','BOTTLES':'BOTT','BTL':'BOTT','PACKS':'PACK','PKT':'PACKET',
            'NO':'NOS','PIECE':'PCS','PIECES':'PCS','PC':'PCS','KGS':'KG'}.get(key,key)


def item_key(line):
    import re
    name=normalize(item_name(line))
    return ' '.join((re.findall(r'[^\W_]+(?:[.]\d+)?|[%/+−-]',name))) if name not in ('ITEM','UNKNOWN','N/A') else ''


def similar_item(line, orders):
    import re
    aliases={'LIQ':'LIQUID','DET':'DETERGENT','GLAS':'GLASS','PWD':'POWDER','PKT':'PACKET'}
    def terms(x):
        return {aliases.get(t,t) for t in re.findall(r'[A-Z0-9]+',item_key(x).upper()) if t not in {'AND','THE','OF','FOR'}}
    def sizes(x):
        return set(re.findall(r'\b[0-9]+(?:[.][0-9]+)?\s*(?:ML|L|G|KG|MG|MM|CM|PCS)\b',str(item_name(x)).upper()))
    tokens=terms(line)
    candidates=[]
    for j,po in enumerate(orders):
        other=terms(po)
        shared=tokens & other
        if len([t for t in shared if t.isalpha() and len(t)>2])<2:
            continue
        if not (tokens<=other or other<=tokens or len(shared)/len(tokens|other)>=0.7):
            continue
        if any(line.get(k) and po.get(k) and normalize(str(line[k]))!=normalize(str(po[k]))
               for k in ('item_code','brand','model_number','pack_size','pack_unit','hsn_sac')):
            continue
        if sizes(line) and sizes(po) and sizes(line)!=sizes(po):
            continue
        candidates.append(j)
    return candidates if len(candidates)==1 else []


def _compare(order, invoices, links, grand_margin, item_margin):
    approved={(v['invoice'],v['line']):v['po'] for v in links or []}
    applied=set()
    assignments=[]
    inferred=set()
    if len(approved)!=len(links or []):
        raise ValueError('Duplicate invoice line')
    po_lines=order.get('lines',[])
    oh=order.get('document',{})
    po_number=oh.get('po_number') or oh.get('number')
    po_total=number(order.get('financial',{}).get('grand_total'))
    rows=[]
    documents=[]
    allocated={i:Decimal(0) for i in range(len(po_lines))}
    mapped=[[[] for _ in invoices] for _ in po_lines]
    unresolved=set()
    unknown=set()
    incomplete_mapping=False
    extras=[]
    currencies=[currency(d.get('document',{}).get('currency')) for d in [order]+[b for _,b in invoices]]
    known=set(currencies)-{''}
    provisional='' in currencies and len(known)<=1
    same_currency=len(known)<=1
    warning=('Different currencies. Monetary totals cannot be combined.' if not same_currency else
             'Currency missing. Differences assume the same currency. Confirm currency in verification.' if provisional else '')
    seen_invoices=set()
    def within(expected,delta,margin):
        return expected is not None and delta is not None and abs(delta)*100<=abs(expected)*margin

    def row(doc, check, expected, actual, state, detail='', difference=None):
        rows.append(dict(document=doc,check=check,expected=text(expected),actual=text(actual),
                         difference=text(difference),status=state,detail=detail))
    def equality(doc,check,expected,actual):
        state='Missing' if not normalize(expected) or not normalize(actual) else 'Match' if normalize(expected)==normalize(actual) else 'Mismatch'
        row(doc,check,expected,actual,state)
    for column,(key,bill) in enumerate(invoices):
        h=bill.get('document',{})
        label=h.get('number') or key
        total=number(bill.get('financial',{}).get('grand_total'))
        documents.append(dict(document=label,po_number=h.get('po_number'),total=text(total)))
        equality(label,'PO number',po_number,h.get('po_number'))
        equality(label,'Currency',currencies[0],currencies[column+1])

        identity=(normalize(bill.get('vendor',{}).get('gstin')),normalize(h.get('number')))
        if not identity[1]:
            row(label,'Invoice number',None,None,'Missing')
        elif all(identity) and identity in seen_invoices:
            row(label,'Invoice number',None,h.get('number'),'Mismatch','Possible duplicate invoice within this project.')
        seen_invoices.add(identity)
        for party in ('vendor','buyer'):
            equality(label,party.title()+' GSTIN',order.get(party,{}).get('gstin'),bill.get(party,{}).get('gstin'))
        row(label,'Invoice grand total',None,total,'Missing' if total is None else 'Recorded','Printed value; not compared against the full order total for a partial invoice.')
        if not bill.get('lines'):
            row(label,'Line items',None,None,'Missing','No extracted line items.')
            incomplete_mapping=True; unresolved.add(column)
        for i,line in enumerate(bill.get('lines',[]),1):
            prefix=f'Line {i}: '
            ref=normalize(line.get('po_line_reference'))
            code=normalize(line.get('item_code'))
            name=item_key(line)
            candidates=[]
            if ref:
                candidates=[j for j,p in enumerate(po_lines) if normalize(p.get('po_line_reference') or str(p.get('row_number') or ''))==ref]
            if len(candidates)!=1 and code:
                candidates=[j for j,p in enumerate(po_lines) if normalize(p.get('item_code'))==code]
            if len(candidates)!=1 and name:
                candidates=[j for j,p in enumerate(po_lines) if item_key(p)==name]
            if len(candidates)!=1 and line.get('original_description'):
                desc=normalize(line['original_description'])
                candidates=[j for j,p in enumerate(po_lines) if normalize(p.get('original_description'))==desc and desc]
            if len(candidates)==1 and code:
                other=normalize(po_lines[candidates[0]].get('item_code'))
                if other and code!=other:
                    candidates=[]
            pair=(column+1,i)
            if not candidates and not ref and pair not in approved:
                candidates=similar_item(line,po_lines)
                if candidates:
                    inferred.add(candidates[0])
            if pair in approved:
                target=approved[pair]-1
                if not -1<=target<len(po_lines):
                    raise ValueError('Invalid reviewed link')
                candidates=[] if target==-1 else [target]
                applied.add(pair)
            assignments.append(dict(invoice=column+1,line=i,po=candidates[0]+1 if len(candidates)==1 else 0))
            if len(candidates)!=1:
                extras.append((column,i,line))
                row(label,prefix+'PO line',None,item_name(line),'Unmapped','No unique PO line; quantity and amount comparisons skipped.')
                incomplete_mapping=True; unresolved.add(column)
                continue
            j=candidates[0]; po=po_lines[j]; mapped[j][column].append(line)
            expected_ref=normalize(po.get('po_line_reference') or str(po.get('row_number') or ''))
            row(label,prefix+'PO line reference',po.get('po_line_reference') or po.get('row_number'),line.get('po_line_reference'),
                'Missing' if not ref or not expected_ref else 'Match' if ref==expected_ref else 'Mismatch','Matched by explicit reference or unique exact item identity; verify the mapping.')
            if pair in applied:
                row(label,prefix+'Reviewed link',item_name(po),item_name(line),'Linked','Reviewer confirmed the item link. Original names retained.')
            if j in inferred and pair not in approved and item_key(po)!=name:
                row(label,prefix+'Item',item_name(po),item_name(line),'Check name','Similar wording. Confirm the product and pack size with Ivy.')
            else:
                equality(label,prefix+'Item',item_name(po),item_name(line))
            row(label,prefix+'Unit',po.get('uom'),line.get('uom'),'Recorded','Reference only. Quantities and rates are compared numerically without unit conversions.')
            currency_ok=bool(currencies[0]) and currencies[0]==currencies[column+1]
            qty=number(line.get('quantity')); ordered=number(po.get('ordered_quantity') or po.get('quantity'))
            if qty is None or qty<0:
                unknown.add(j)
                row(label,prefix+'Quantity',ordered,qty,'Missing' if qty is None else 'Not checked','Requires a nonnegative quantity.')
            else:
                allocated[j]+=qty
                row(label,prefix+'Quantity',ordered,qty,'Missing' if ordered is None else 'Mismatch' if qty>ordered else 'Recorded','Cumulative quantity is checked across invoices.')
            rate=number(line.get('unit_price')); expected_rate=number(po.get('unit_price'))
            comparable=currency_ok
            delta=rate-expected_rate if comparable and rate is not None and expected_rate is not None else None
            row(label,prefix+'Unit price',expected_rate,rate,'Missing' if rate is None or expected_rate is None else 'Not checked' if not comparable else 'Match' if delta==0 else 'Acceptable' if within(expected_rate,delta,item_margin) else 'Mismatch',difference=delta)
            impact=delta*qty if delta is not None and qty is not None and qty>=0 else None
            row(label,prefix+'Price variance before tax/discount',None,impact,'Not checked' if impact is None else 'Match' if impact==0 else 'Acceptable' if within(expected_rate,delta,item_margin) else 'Mismatch','Billed quantity Ã— unit-price difference.',impact)
            actual_taxable=number(line.get('taxable_value')); po_taxable=number(po.get('taxable_value'))
            expected_taxable=(po_taxable*qty/ordered).quantize(Decimal('.01'),rounding=ROUND_HALF_UP) if comparable and po_taxable is not None and qty is not None and ordered and ordered>0 else None
            diff=actual_taxable-expected_taxable if actual_taxable is not None and expected_taxable is not None else None
            row(label,prefix+'Taxable amount',expected_taxable,actual_taxable,'Missing' if actual_taxable is None or po_taxable is None else 'Not checked' if diff is None else 'Match' if diff==0 else 'Mismatch','PO taxable amount prorated to billed quantity; discounts and rounding may need review.',diff)
    for j,po in enumerate(po_lines):
        item=item_name(po) or f'PO line {j+1}'
        ordered=number(po.get('ordered_quantity') or po.get('quantity')); qty=allocated[j]
        if j in unknown or any(not mapped[j][c] for c in unresolved) or ordered is None:
            row('Project',item+' â€” cumulative quantity',ordered,None,'Missing','Some quantities or mappings are unavailable; known billed subtotal '+str(qty)+'.')
        else:
            row('Project',item+' â€” cumulative quantity',ordered,qty,'Mismatch' if qty>ordered else 'Match' if qty==ordered else 'Partial','Billed quantity across this project; not approved ledger consumption.',qty-ordered)
    if applied!=set(approved):
        raise ValueError('Unknown invoice line')
    totals=[number(d['total']) for d in documents]

    combined=sum(totals,Decimal(0)) if same_currency and all(t is not None for t in totals) and totals else None
    row('Project','Combined invoice amount',po_total,combined,'Not checked' if provisional else 'Missing' if po_total is None or combined is None else 'Acceptable' if combined!=po_total and within(po_total,combined-po_total,grand_margin) else 'Mismatch' if combined>po_total else 'Match' if combined==po_total else 'Below PO',
        'Printed grand totals only; partial billing, taxes and charges can cause differences. Not payable authorization.',combined-po_total if combined is not None and po_total is not None else None)
    matrix=[]
    def add(label,values,kind='money',valid=True,margin=None):
        expected,*parts=values
        missing=any(v is None or v=='' for v in values)
        total=delta=None
        if kind=='text':
            status='Mismatch' if expected and any(v and normalize(v)!=normalize(expected) for v in parts) else 'Missing' if missing else 'Match'
        elif missing or not valid:
            status='Missing' if missing else 'Not comparable'
        else:
            total=sum(parts,Decimal(0))
            delta=total-expected
            status='Match' if delta==0 else 'Above PO' if delta>0 else 'Below PO'
        if margin is not None and delta and within(expected,delta,margin):
            status='Acceptable'
        if kind=='money' and provisional and delta is not None:
            status='Confirm currency'
        matrix.append(dict(label=label,kind=kind,values=list(map(text,values)),total=text(total),difference=text(delta),status=status))
    docs=[order]+[b for _,b in invoices]
    finances=[d.get('financial',{}) for d in docs]
    add('PO number',[po_number]+[d.get('document',{}).get('po_number') for d in docs[1:]],'text')
    add('Grand total',[number(f.get('grand_total')) for f in finances],valid=same_currency,margin=grand_margin)
    add('Currency',currencies,'text')
    def item_row(label,values,status):
        matrix.append(dict(label=label,kind='item',values=values,total=None,difference=None,status=status))
    def subtotal(group,field):
        vals=[number(l.get(field)) for l in group]
        return None if None in vals else sum(vals,Decimal(0))
    for j,groups in enumerate(mapped):
        line=po_lines[j]
        unit=unit_key(line.get('uom'))
        names=[item_name(line) or line.get('item_code')]
        quantities=[number(line.get('ordered_quantity') or line.get('quantity'))]
        active=[l for group in groups for l in group]
        for col,group in enumerate(groups):
            names.append(' / '.join(item_name(l) or l.get('item_code') or 'Unnamed' for l in group) if group else '—')
            quantities.append(None if not group and col in unresolved else subtotal(group,'quantity'))
        state=('Unmapped' if not active else 'Missing' if not item_key(line) or any(not item_key(l) for l in active)
               else 'Match' if all(item_key(l)==item_key(line) for l in active) else 'Check name')
        if j+1 in approved.values():
            state='Linked · review' if state!='Match' else 'Linked'
        if j in inferred:
            state='Similar - review'
        item_row(f'Item {j+1}',names,state)
        add(f'Qty {j+1}'+(f' ({unit})' if unit else ''),quantities,'qty')
        rate=number(line.get('unit_price'))
        billed_rates=[number(l.get('unit_price')) for l in active]
        if rate is not None or any(v is not None for v in billed_rates):
            values=[text(rate)]+[' / '.join(text(number(l.get('unit_price'))) or 'Missing' for l in g) if g else '-' for g in groups]
            status=('Missing' if rate is None or not billed_rates or None in billed_rates else
                    'Not comparable' if not same_currency else
                    'Confirm currency' if provisional else
                    'Mismatch' if any(not within(rate,v-rate,item_margin) for v in billed_rates) else 'Acceptable' if any(v!=rate for v in billed_rates) else 'Match')
            weighted=variance=None
            weights=[number(l.get('quantity')) for l in active]
            if (same_currency and not provisional and active and None not in billed_rates
                    and all(q is not None and q>=0 for q in weights) and sum(weights)>0):
                mean=sum(q*r for q,r in zip(weights,billed_rates))/sum(weights)
                weighted=mean.quantize(Decimal('0.00000001'),rounding=ROUND_HALF_UP)
                if rate is not None:
                    variance=weighted-rate
            matrix.append(dict(label=f'Unit price {j+1}',kind='rate',values=values,total=text(weighted),difference=text(variance),status=status))
        for field,title in [('total_amount','Line total'),('taxable_value','Taxable value')]:
            if field=='taxable_value' and not any(number(l.get(field)) is not None for l in [line]+active):
                continue
            amounts=[number(line.get(field))]+[None if not g and c in unresolved else subtotal(g,field) for c,g in enumerate(groups)]
            add(f'{title} {j+1}',amounts,valid=same_currency,margin=item_margin if field=='total_amount' else None)
        if any(l.get('gross_amount') is not None for l in [line]+active):
            add(f'Gross amount {j+1}',[number(line.get('gross_amount'))]+[None if not g and c in unresolved else subtotal(g,'gross_amount') for c,g in enumerate(groups)],valid=same_currency,margin=item_margin)
        if any(number(l.get('total_amount')) is None for l in [line]+active):
            def gross(l,po=False):
                q=number((l.get('ordered_quantity') if po else None) or l.get('quantity'))
                rate=number(l.get('unit_price'))
                if l.get('price_basis_quantity') and number(l['price_basis_quantity'])!=1:
                    return None
                return q*rate if q is not None and rate is not None else None
            amounts=[gross(line,True)]
            for c,g in enumerate(groups):
                vals=[gross(l) for l in g]
                amounts.append(None if None in vals or not g and c in unresolved else sum(vals,Decimal(0)))
            if any(v is not None for v in amounts):
                add(f'Qty × rate {j+1}',amounts,valid=same_currency,margin=item_margin)
    for col,i,l in extras:
        for title,value in [('Unmapped item',item_name(l) or l.get('item_code')),
                            ('Quantity',str(l.get('quantity') or 'Missing')+' '+str(l.get('uom') or '')),
                            ('Line total',l.get('total_amount')),('Taxable value',l.get('taxable_value')),('Unit price',l.get('unit_price'))]:
            vals=['—']*len(docs)
            vals[col+1]=text(value)
            item_row(f'{title} · line {i}',vals,'Unmapped')

    if not incomplete_mapping and not unknown and len(po_lines)>1:
        columns=list(zip(*(r['values'] for r in matrix if r['kind']=='qty')))
        add('Total quantity (numeric only)',[sum(map(Decimal,c)) if None not in c else None for c in columns],'qty')
    add('Taxable amount',[number(f.get('taxable_total')) for f in finances],valid=same_currency)
    tax_keys=[k for k in ('igst','cgst','sgst','utgst','cess') if any(f.get(k) is not None for f in finances)]
    def taxes(d,f):
        components=[number(f.get(k)) for k in tax_keys]
        if components and None not in components:
            return sum(components)
        listed=[number(t.get('amount')) for t in d.get('taxes',[])]
        return sum(listed) if listed and None not in listed and all(v is None for v in components) else None
    add('Total tax',[taxes(d,f) for d,f in zip(docs,finances)],valid=same_currency)
    for k in tax_keys+['subtotal','line_discount_total','header_discount','freight','packing_forwarding','additional_charges','round_off']:
        if any(f.get(k) is not None for f in finances):
            add(k.upper() if k in tax_keys else k.replace('_',' ').capitalize(),[number(f.get(k)) for f in finances],valid=same_currency)

    for party in ('vendor','buyer'):
        add(party.title()+' GSTIN',[d.get(party,{}).get('gstin') for d in docs],'text')
    return dict(similar_matching=True,grand_margin=text(grand_margin),item_margin=text(item_margin),weighted_rates=True,assignments=assignments,links=links or [],unmapped=[[c+1,i] for c,i,_ in extras],matrix=matrix,currency=currencies[0],currency_warning=warning,item_review=True,po_number=po_number,po_total=text(po_total),invoice_total=text(combined),documents=documents,rows=rows)
