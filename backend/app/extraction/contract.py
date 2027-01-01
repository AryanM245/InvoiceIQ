"""Version 1 field definitions mirrored from the standalone schema contract."""
HEAD = 'type subtype number date currency invoice_number invoice_date po_number po_date work_order_number grn_number grn_date original_invoice_number original_invoice_date'
LINE = '''row_number po_line_reference product_name original_description item_code hsn_sac brand
model_number pack_size pack_unit pack_count quantity uom ordered_quantity received_quantity
rejected_quantity accepted_quantity unit_price price_basis_quantity price_basis_unit gross_amount
discount_rate discount_amount taxable_value gst_rate total_amount batch_number manufacturing_date expiry_date'''
FIN = '''subtotal line_discount_total header_discount taxable_total cgst sgst utgst igst cess
freight packing_forwarding additional_charges round_off grand_total amount_paid balance_due'''
TAX = 'kind taxable_base rate amount'
CHARGE = 'label kind line_reference basis_description basis_amount rate amount taxable_value'
SPEC = 'attribute value unit qualifier'


def blank(names):
    return {name:dict(raw=None,value=None,confidence=None,sources=[],origin=None,status='missing')
            for name in names.split()}


def party():
    obj = blank('legal_name gstin pan state_name state_code')
    for k in ['billing_address','shipping_address']:
        obj[k] = blank('full_text locality city state postal_code country')
    return obj


def envelope(count, charges):
    doc = blank(HEAD)
    doc['electronic'] = blank('irn acknowledgement_number acknowledgement_date acknowledgement_time eway_bill_number eway_bill_date valid_until')
    doc['terms'] = blank('payment_terms due_date delivery_terms delivery_date payment_reference')
    return dict(document=doc,vendor={**party(),**blank('email phone')},buyer=party(),
                supply=blank('place_of_supply state_code ship_from ship_to reverse_charge tax_inclusive'),
                lines=[dict(**blank(LINE),specifications=[blank(SPEC)],taxes=[blank(TAX)]) for _ in range(count)],
                charges=[dict(**blank(CHARGE),taxes=[blank(TAX)]) for _ in range(charges)],
                taxes=[blank(TAX)],financial=blank(FIN),annotations=[])


def leaves(node, prefix=''):
    if node is None:
        return
    if isinstance(node,list):
        for i,x in enumerate(node):
            yield from leaves(x,f'{prefix}[{i}]')
    elif 'sources' in node:
        yield prefix,node
    else:
        for k,x in node.items():
            yield from leaves(x, prefix+'.'+k if prefix else k)


def plain(node):
    if node is None:
        return None
    if isinstance(node,list):
        return [plain(x) for x in node]
    if 'sources' in node:
        return node['value']
    return {k:plain(v) for k,v in node.items()}
