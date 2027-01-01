"""Exact arithmetic for the supported INR goods policy."""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from datetime import date

ZERO = Decimal('0')


def num(value):
    if isinstance(value, (float, bool)) or value is None:
        raise ValueError("Expected exact decimal")
    try:
        d = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Invalid decimal") from exc
    if not d.is_finite() or d.as_tuple().exponent < -8 or d.adjusted() > 17:
        raise ValueError("Decimal outside supported range")
    return d


def money(value):
    return value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)


def normalize(value):
    return ' '.join((value or '').upper().split())


def identity(doc):
    h = doc['document']
    when = date.fromisoformat(h['date'])
    return (normalize(doc['vendor']['gstin']), normalize(doc['buyer']['gstin']),
            when.year - int(when.month < 4), h['type'], normalize(h['invoice_number']))


def validate_amounts(bill, flag, policy):
    gross = discounts = tax = ZERO
    if bill['document']['currency'] != 'INR' or not bill['lines']:
        flag('UNSUPPORTED')
    for i, line in enumerate(bill['lines']):
        q, price, rate = map(num, (line['quantity'], line['unit_price'], line['discount_rate']))
        if q <= 0 or price < 0 or not 0 <= rate <= 100:
            flag('INVALID_LINE', i)
        amount = money(q*price)
        discount = money(amount*rate/100)
        net = amount-discount
        if num(line['discount_amount']) != discount:
            flag('DISCOUNT', i, discount, line['discount_amount'])
        if num(line['taxable_value']) != net:
            flag('TAXABLE', i, net, line['taxable_value'])
        gst = money(net*num(policy['igst'])/100)
        parts = line['taxes']
        if (num(line['gst_rate']) != num(policy['igst']) or len(parts)!=1
                or parts[0]['kind']!='IGST' or num(parts[0]['rate'])!=num(policy['igst'])
                or num(parts[0]['amount'])!=gst or num(parts[0]['taxable_base'])!=net):
            flag('GST', i)
        if num(line['total_amount']) != net+gst:
            flag('LINE_TOTAL', i, net+gst, line['total_amount'])
        gross += amount
        discounts += discount
        tax += gst
    f = bill['financial']
    net = gross-discounts
    freight, packing = num(f['freight']), num(f['packing_forwarding'])
    if freight:
        flag('FREIGHT', expected=0, actual=freight)
    if packing:
        flag('PACKING', expected=0, actual=packing)
    if any(num(f.get(k) or 0) for k in ('additional_charges','header_discount','cess','sgst','utgst','cgst')):
        flag('UNSUPPORTED')
    charges = bill['charges']
    if sum((num(c['amount']) for c in charges), ZERO) != freight+packing:
        flag('CHARGE_TOTAL')
    for c in charges:
        if c.get('rate') is not None and money(net*num(c['rate'])/100)!=num(c['amount']):
            flag('CHARGE_TOTAL')
    base = net+freight+packing
    tax += money((freight+packing)*num(policy['igst'])/100)
    rounding = num(f['round_off'])
    if abs(rounding)>num(policy['round_tolerance']):
        flag('ROUNDING', expected=0, actual=rounding)
    parts=bill['taxes']
    if (len(parts)!=1 or parts[0]['kind']!='IGST' or num(parts[0]['rate'])!=num(policy['igst'])
            or num(parts[0]['amount'])!=tax or num(parts[0]['taxable_base'])!=base):
        flag('GST', expected=tax, actual=f['igst'])
    for field,expected,code in [('subtotal',gross,'SUBTOTAL'),('line_discount_total',discounts,'DISCOUNT'),
                                ('taxable_total',base,'TAXABLE'),('igst',tax,'GST'),
                                ('grand_total',base+num(f['igst'])+rounding,'TOTAL')]:
        if num(f[field])!=expected:
            flag(code,expected=expected,actual=f[field])
    return dict(taxable=str(base),igst=str(tax),grand_total=str(base+tax+rounding))
