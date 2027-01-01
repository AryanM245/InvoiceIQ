import re, time, platform
from importlib.metadata import version
from collections import defaultdict
from typing import Protocol
from decimal import DecimalException
from pydantic import BaseModel, ConfigDict
from .contract import envelope, blank, LINE, SPEC, CHARGE, TAX, plain, leaves
from .readers import pages
from ..reconciliation.rules import validate_amounts
from ..reconciliation.engine import DEFAULT

TITLES={'proforma_invoice':r'pro\s*forma invoice','credit_note':'credit note','debit_note':'debit note',
        'delivery_challan':'delivery challan','eway_bill':r'e[- ]?way bill','grn':r'goods receipt(?: note)?|grn',
        'purchase_order':'purchase order','gst_invoice':'tax invoice|gst invoice'}
CORE=('purchase_order','gst_invoice','grn')
LABELS={'document no':'number','invoice no':'invoice_number','order ref':'po_number','po no':'po_number',
        'date':'date','currency':'currency','terms':'terms.payment_terms','irn':'electronic.irn',
        'work order':'work_order_number','grn no':'grn_number','e-way bill no':'electronic.eway_bill_number',
        'invoice':'invoice_number','place of supply':'supply.place_of_supply'}
FIN={'gross goods':'subtotal','subtotal':'subtotal','discount':'line_discount_total','freight':'freight',
     'packing':'packing_forwarding','taxable':'taxable_total','igst':'igst','cgst':'cgst','sgst':'sgst',
     'cess':'cess','round-off':'round_off','grand total':'grand_total','additional charges':'additional_charges'}
COLS={'po line':'po_line_reference','item':'product_name','description':'original_description','hsn':'hsn_sac',
      'spec':'spec','unit':'uom','qty':'quantity','rate':'unit_price','disc %':'discount_rate','net':'taxable_value',
      'total':'total_amount','received':'received_quantity','rejected':'rejected_quantity','accepted':'accepted_quantity',
      'item code':'item_code','model':'model_number','gst %':'gst_rate','quantity':'quantity','unit price':'unit_price'}

class Provider(Protocol):
    def extract(self,data:bytes,ext:str,hint:str)->list[dict]: ...

class Observation(BaseModel):
    model_config=ConfigDict(extra='forbid')
    raw:str|None
    value:str|None
    origin:str|None
    confidence:float|None
    sources:list[dict]
    status:str

def check(fields):
    for _,leaf in leaves(fields):
        Observation.model_validate(leaf)
    warnings=[]
    values=plain(fields)
    if values['document']['type']=='gst_invoice':
        try:
            validate_amounts(values,lambda code,*args,**kw:warnings.append(code),DEFAULT)
        except (ArithmeticError,DecimalException,ValueError,KeyError,TypeError,IndexError):
            warnings.append('Incomplete amounts')
    return list(dict.fromkeys(warnings))

def key(v):
    return v.strip(' .:\t').lower()

def classify(cells):
    for kind,pattern in TITLES.items():
        for cell in cells[:40]:
            if re.fullmatch(pattern,key(cell[2])):
                return kind,cell
    return 'unknown',None

def parse(cells,meta,hint):
    kind,title=classify(cells)
    source=meta['origin']
    fields=envelope(0,0)
    fields.update(taxes=[],annotations=None)
    doc=fields['document']
    def put(target,k,cell,value=None):
        if not cell or not cell[2].strip():
            return
        raw=cell[2]
        for part in k.split('.')[:-1]:
            target=target[part]
        obs=target[k.split('.')[-1]]
        normalized=value if value is not None else raw.strip()
        if re.fullmatch(r'-?\d{1,3}(,\d{2,3})+(\.\d+)?',normalized) and k in set(FIN.values())|{'amount','unit_price','quantity','total_amount','taxable_value'}:
            normalized=normalized.replace(',','')
        obs.update(raw=raw,value=normalized,origin=source,sources=[cell[3]],
                   status='uncertain' if source=='printed' else 'observed')
    put(doc,'type',title,kind)
    rows=defaultdict(list)
    for c in sorted(cells,key=lambda a:a[:2]):
        rows[c[0]].append(c)
    rows=list(rows.values())
    labels=LABELS.copy()
    if kind=='purchase_order':
        for prefix in ('order','purchase order','po','p.o.'):
            for suffix in (' no',' number',' #','#'):
                labels[prefix+suffix]='po_number'
            labels[prefix+' date']='po_date'
    columns=[]
    for i,row in enumerate(rows):
        names=[key(c[2]) for c in row]
        if len(set(names)&COLS.keys())>=3:
            columns=names
            continue
        if columns and len(row)==len(columns) and ('po line' not in columns or re.fullmatch(r'[\w.-]+',row[columns.index('po line')][2])) and not set(names)&FIN.keys():
            line=dict(**blank(LINE),specifications=[],taxes=[])
            for name,c in zip(columns,row):
                k=COLS.get(name)
                if k=='spec':
                    line['specifications']=[blank(SPEC)]
                    put(line['specifications'][0],'value',c)
                elif k:
                    put(line,k,c)
                    if k=='accepted_quantity':
                        put(line,'quantity',c)
                    if kind=='purchase_order' and k=='quantity':
                        put(line,'ordered_quantity',c)
            fields['lines'].append(line)
            continue
        if fields['lines'] and '/' in row[0][2] and len(row)>=2 and not row[0][2].startswith('Inspection'):
            line=fields['lines'][-1]
            put(line,'original_description',row[0])
            if line['specifications']:
                spec=line['specifications'][0]
                put(spec,'attribute',row[1])
                if names[1]=='model':
                    line['model_number']=spec['value'].copy()
            if len(row)>=8 and names[2]=='igst' and names[6]=='discount':
                tax=blank(TAX)
                for k,j in [('kind',2),('rate',3),('amount',5)]:
                    put(tax,k,row[j])
                tax['taxable_base']=line['taxable_value'].copy()
                line['taxes']=[tax]
                put(line,'gst_rate',row[3])
                put(line,'discount_amount',row[7])
            continue
        if 'buyer' in names and 'vendor' in names and i+3<len(rows):
            for party in ('vendor','buyer'):
                j=names.index(party)
                target=fields[party]
                for offset,k in [(1,'legal_name'),(2,'billing_address.full_text')]:
                    if len(rows[i+offset])==2:
                        put(target,k,rows[i+offset][j])
                ids=rows[i+3]
                if len(ids)==6 and key(ids[3*j][2])=='gstin':
                    put(target,'gstin',ids[3*j+1])
                    put(target,'state_name',ids[3*j+2])
        if names[0] in ('packing & forwarding','freight') and len(row) in (2,4) and (len(row)==2 or '%' in names[3]):
            charge=dict(**blank(CHARGE),taxes=None)
            for k,j in [('label',0),('amount',1),('taxable_value',1)]:
                put(charge,k,row[j])
            if len(row)==4:
                put(charge,'rate',row[2])
            fields['charges'].append(charge)
        for j,name in enumerate(names[:-1]):
            c=row[j+1]
            if name in labels and names[j+1] not in labels:
                k=labels[name]
                put(fields if k.startswith('supply.') else doc,k,c)
            if name in FIN:
                if j+3<len(row) and names[j+2]=='%' and name in ('igst','cgst','sgst'):
                    tax=blank(TAX)
                    put(tax,'kind',row[j])
                    put(tax,'rate',c)
                    c=row[j+3]
                    put(tax,'amount',c)
                    fields['taxes'].append(tax)
                if re.fullmatch(r'[-+]?[\d,.]+',c[2]):
                    put(fields['financial'],FIN[name],c)
        for cell in row:
            text=cell[2].strip()
            inline={**labels,**FIN} if len(row)==1 else {k:v for k,v in labels.items() if kind=='purchase_order' and v in ('po_number','po_date')}
            for name,k in inline.items():
                m=re.fullmatch(re.escape(name)+r'[.:# ]+\s*(\S+)',text,re.I)
                if m and (k not in ('po_number','po_date') or any(ch.isalnum() for ch in m[1])):
                    put(fields['financial'] if name in FIN else fields if k.startswith('supply.') else doc,k,cell,m[1])
    prefix={'purchase_order':'po','grn':'grn','gst_invoice':'invoice','proforma_invoice':'invoice','eway_bill':'eway_bill'}.get(kind)
    if prefix:
        for k in ('number','date'):
            target=doc['electronic'] if kind=='eway_bill' else doc
            if kind=='purchase_order' and target[prefix+'_'+k]['value']:
                if not doc[k]['value']:
                    doc[k]=target[prefix+'_'+k].copy()
            elif doc[k]['value']:
                target[prefix+'_'+k]=doc[k].copy()
            elif target[prefix+'_'+k]['value']:
                doc[k]=target[prefix+'_'+k].copy()
    for tax in fields['taxes']:
        tax['taxable_base']=fields['financial']['taxable_total'].copy()
    return dict(kind=kind,fields=fields,segments=[meta],warnings=(
        ['Check document type'] if kind=='unknown' or hint not in ('unknown',kind) else []))

class Local:
    def __init__(self,mode='auto'):
        self.mode=mode

    def extract(self,data,ext,hint='unknown',stage=lambda s:None):
        started=time.monotonic()
        parts=list(pages(data,ext,self.mode))
        if not any(cells for cells,_ in parts):
            raise ValueError('No readable text')
        stage('Extracting')
        result=[]
        for cells,meta in parts:
            if len(cells)>50000 or sum(len(x[2]) for x in cells)>500000:
                raise ValueError
            package={'xlsx':'openpyxl','xls':'xlrd','pypdf':'pypdf'}.get(meta['reader'])
            meta['version']=version(package) if package else platform.version() if meta['reader']=='windows-ocr' else None
            part=parse(cells,meta,hint)
            num=part['fields']['document']['number']['value']
            if result and num and result[-1]['kind']==part['kind'] and result[-1]['fields']['document']['number']['value']==num:
                prior=result[-1]
                prior['segments'].append(meta)
                prior['fields']['lines'].extend(part['fields']['lines'])
                prior['warnings'].append('Check continuation pages and totals')
            else:
                result.append(part)
        stage('Validating')
        for part in result:
            part['warnings']+=check(part['fields'])
            part.update(provider='local-v1',processing_ms=round(1000*(time.monotonic()-started),1),
                        uncertain=[k for k,v in leaves(part['fields']) if v['status']=='uncertain'],
                        missing=[k for k,v in leaves(part['fields']) if v['value'] is None])
        return result

