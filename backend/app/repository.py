from datetime import date
from hashlib import sha256
import json
from sqlalchemy import select, and_
from .db import v1 as m
from .reconciliation.rules import num, normalize


class Conflict(Exception):
    pass


class Denied(Exception):
    pass


def digest(obj):
    return sha256(json.dumps(obj,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def provision(conn,name,credentials,rules):
    """Local bootstrap only. Store a fingerprint of each high-entropy bearer token."""
    wid=conn.execute(m.workspace.insert().values(name=name)).inserted_primary_key[0]
    for role,token in credentials.items():
        user=conn.execute(m.user.insert().values(subject=digest(token))).inserted_primary_key[0]
        conn.execute(m.membership.insert().values(workspace_id=wid,user_id=user,role=role))
    conn.execute(m.policy.insert().values(workspace_id=wid,version=1,rules=rules))
    return wid


class Ledger:
    def __init__(self,conn,workspace_id,token,write=True,*,session_member=None):
        self.db=conn
        self.wid=workspace_id
        stmt=select(m.membership).join(m.user).where(m.membership.c.workspace_id==self.wid,
                                                    m.membership.c.id==session_member if session_member else m.user.c.subject==digest(token))
        member=conn.execute(stmt).mappings().one_or_none()
        if not member:
            raise Denied()
        self.actor=member['id']
        self.role=member['role']
        if write:
            # One serialization point per workspace for all ledger mutations.
            conn.execute(select(m.workspace.c.id).where(m.workspace.c.id==self.wid).with_for_update()).one()

    def require(self,role):
        if self.role!=role:
            raise Denied()

    def query(self,table,**filters):
        return select(table).where(table.c.workspace_id==self.wid).filter_by(**filters)

    def one(self,table,**filters):
        return self.db.execute(self.query(table,**filters)).mappings().one_or_none()

    def insert(self,table,**values):
        stmt=table.insert().values(workspace_id=self.wid,**values)
        return self.db.execute(stmt).inserted_primary_key[0]

    def update(self,table,key,**values):
        stmt=table.update().where(table.c.workspace_id==self.wid,table.c.id==key)
        if self.db.execute(stmt.values(**values)).rowcount!=1:
            raise Conflict('Missing record')

    def event(self,action,document_id,**detail):
        self.insert(m.audit,actor_id=self.actor,document_id=document_id,action=action,detail=detail)

    def registration(self,role,party):
        gstin=normalize(party['gstin'])
        if not gstin or not party['legal_name']:
            raise ValueError('Missing identity')
        existing=self.one(m.party,role=role,gstin=gstin)
        if existing:
            if normalize(existing['legal_name'])!=normalize(party['legal_name']):
                raise Conflict('Registration name requires verification')
            return existing['id']
        return self.insert(m.party,role=role,gstin=gstin,legal_name=party['legal_name'])

    def current(self):
        d,r=m.document.c,m.revision.c
        stmt=select(d.external_id,d.id,d.version,r.id.label('rev'),r.payload).join_from(m.document,m.revision,
            and_(d.id==r.document_id,d.version==r.version,d.workspace_id==r.workspace_id)).where(d.workspace_id==self.wid)
        return {x.external_id:x for x in self.db.execute(stmt)}

    def approved(self):
        return set(self.db.scalars(self.query(m.decision,action='approve').with_only_columns(m.decision.c.document_id)))

    def header(self,typ,rev):
        return self.one(m.headers[typ],revision_id=rev)['id']

    def line(self,typ,rev,**filters):
        return self.one(m.lines[typ],header_id=self.header(typ,rev),**filters)['id']

    def intake(self,command):
        self.require('reviewer')
        payload={'values':command.values,'uncertain':command.uncertain}
        fields=command.values
        h=fields['document']
        typ={'purchase_order':'purchase_order','grn':'receipt','gst_invoice':'invoice',
             'proforma_invoice':'invoice'}[h['type']]
        ext=command.external_id
        old=self.one(m.document,external_id=ext)
        version=old['version'] if old else 0
        if old:
            previous=self.one(m.revision,document_id=old['id'],version=version)
            if previous['digest']==digest(payload):
                return dict(id=old['id'],version=version)
            if old['kind']!=h['type'] or self.one(m.decision,document_id=old['id']):
                raise Conflict('Finalized or incompatible document')
            if typ!='invoice' and self.approved():
                raise Conflict('Post-approval supply amendments require separate investigation')
        if version!=command.expected_version:
            raise Conflict('Stale document version')
        if typ!='invoice':
            if not h['number'] or not h['po_number'] or command.uncertain:
                raise ValueError('Verify supply documents before intake')
            for key,other in self.current().items():
                oh=other.payload['values']['document']
                if key!=ext and oh['type']==h['type'] and normalize(oh['number'])==normalize(h['number']):
                    raise Conflict('Duplicate supply document')
            if typ=='purchase_order' and normalize(h['number'])!=normalize(h['po_number']):
                raise ValueError('PO number conflict')
        version+=1
        if old:
            did=old['id']
            self.update(m.document,did,version=version)
        else:
            did=self.insert(m.document,external_id=ext,kind=h['type'],version=version)
        rev=self.insert(m.revision,document_id=did,author_id=self.actor,version=version,payload=payload,digest=digest(payload))
        total=fields['financial']['grand_total']
        header=self.insert(m.headers[typ],revision_id=rev,number=h['number'],issued=date.fromisoformat(h['date']),
                           po_number=h['po_number'],total=num(total) if total is not None else None,
                           vendor_id=self.registration('vendor',fields['vendor']),
                           buyer_id=self.registration('buyer',fields['buyer']))
        def component(kind,position,amount,detail):
            self.insert(m.component,revision_id=rev,kind=kind,position=position,amount=num(amount),detail=detail)
        seen=set()
        if not fields['lines']:
            raise ValueError('Empty document')
        for i,row in enumerate(fields['lines']):
            ref=row['po_line_reference']
            if not ref or not row['uom'] or (typ!='invoice' and ref in seen):
                raise ValueError('Missing or repeated supply line key')
            seen.add(ref)
            self.insert(m.lines[typ],header_id=header,position=i,po_line=ref,detail=row,
                        quantity=num(row['quantity']),uom=row['uom'],
                        unit_price=num(row['unit_price']) if row['unit_price'] is not None else None)
            for tax in row['taxes']:
                component('tax',i,tax['amount'],tax)
            if row['discount_amount'] is not None:
                component('discount',i,row['discount_amount'],{'rate':row['discount_rate']})
        for kind in ['tax','charge']:
            for entry in fields['taxes' if kind=='tax' else 'charges']:
                component(kind,None,entry['amount'],entry)
        self.event('revision',did,version=version)
        return dict(id=did,version=version)
