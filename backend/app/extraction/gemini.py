"""Opt-in, backend-only Google generateContent adapter."""
import os,base64,hashlib,json,re,time
from pathlib import Path

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel,ConfigDict,Field
from .contract import blank,envelope,leaves
from .pipeline import check,TITLES
from .readers import validate,MIME,sheets

PROMPT=Path(__file__).with_name('prompt-v1.txt').read_text()
HOME=Path(__file__).resolve().parents[2]/'.local'

class FieldValue(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    path:str=Field(max_length=120)
    raw:str|None
    value:str|None
    page:int=Field(ge=1,le=20)
    handwritten:bool

class Segment(BaseModel):
    model_config=ConfigDict(extra='forbid')
    first_page:int=Field(ge=1,le=20)
    observations:list[FieldValue]=Field(max_length=4000)

class Output(BaseModel):
    model_config=ConfigDict(extra='forbid')
    documents:list[Segment]=Field(min_length=1,max_length=20)


def provider_schema():
    # Keep the remote grammar small: bounding nested arrays and individual
    # values makes the provider's constrained decoding state space too large.
    # Output.model_validate_json still enforces every local constraint.
    observation={
        'type':'object',
        'properties':{
            'path':{'type':'string'},
            'raw':{'type':['string','null']},
            'value':{'type':['string','null']},
            'page':{'type':'integer'},
            'handwritten':{'type':'boolean'},
        },
        'required':['path','raw','value','page','handwritten'],
    }
    segment={
        'type':'object',
        'properties':{'first_page':{'type':'integer'},
                      'observations':{'type':'array','items':observation}},
        'required':['first_page','observations'],
    }
    return {'type':'object','properties':{'documents':{'type':'array','items':segment}},
            'required':['documents']}


def template():
    tree=envelope(1,1)
    tree['annotations']=[blank('kind transcription interpreted_value unit target_line author_as_written date_as_written')]
    return tree

def convert(doc,hint):
    import copy
    tree=template()
    samples={}
    def empty(node,path=''):
        if isinstance(node,list):
            samples[path]=node[0]
            return []
        if 'sources' in node:
            return node
        return {k:empty(v,path+'.'+k if path else k) for k,v in node.items()}
    fields=empty(tree)
    seen=set()
    for o in sorted(doc.observations,key=lambda a:tuple(int(x) for x in re.findall(r'\[(\d+)\]',a.path))):
        if o.value is None:
            continue
        if not o.raw or o.path in seen or o.handwritten and not o.path.startswith('annotations['):
            raise ValueError
        seen.add(o.path)
        node=fields
        prefix=''
        for part in o.path.split('.'):
            m=re.fullmatch(r'([a-z_]+)(?:\[(\d{1,3})\])?',part)
            if not m or m[1] not in node:
                raise ValueError
            node=node[m[1]]
            prefix+=('.' if prefix else '')+m[1]
            if m[2]:
                i=int(m[2])
                if i>len(node) or i>=100:
                    raise ValueError
                if i==len(node):
                    node.append(empty(copy.deepcopy(samples[prefix]),prefix+'[]'))
                node=node[i]
                prefix+='[]'
        if not isinstance(node,dict) or 'sources' not in node:
            raise ValueError
        node.update(raw=o.raw,value=o.value,origin='handwritten' if o.handwritten else 'printed',
                    status='uncertain',sources=[dict(page=o.page)])
    kind=fields['document']['type']['value'] or 'unknown'
    if kind=='purchase_order':
        header=fields['document']
        for general,specific in [('number','po_number'),('date','po_date')]:
            for dest,src in [(specific,general),(general,specific)]:
                if not header[dest]['value'] and header[src]['value']:
                    header[dest]=copy.deepcopy(header[src])
                    seen.add('document.'+dest)
    if kind not in (*TITLES,'unknown'):
        raise ValueError
    return dict(fields=fields,kind=kind,segments=[dict(page=doc.first_page)],warnings=check(fields)+
                (['Check document type'] if kind=='unknown' or hint not in (kind,'unknown') else []),
                uncertain=sorted(seen),missing=[k for k,o in leaves(fields) if o['value'] is None])


class Gemini:
    def __init__(self,transport=None,config=None):
        self.cfg=dotenv_values(HOME/'gemini.env',interpolate=False,encoding='utf-8-sig') if config is None else config
        if config is None and os.getenv('IQ_PUBLIC_ORIGIN'):
            self.cfg={k:os.environ[k] for k in ('GEMINI_API_KEY','GEMINI_MODEL','EXTERNAL_PROCESSING','FREE_TIER_CONFIRMED') if k in os.environ}
        self.transport=transport
        self.cache={}
        self.usage=[]
        self.calls=0
        self.last=0

    def extract(self,data,ext,hint='unknown'):
        c=self.cfg
        model=c.get('GEMINI_MODEL') or 'gemini-3.1-flash-lite'
        digest=hashlib.sha256(data).hexdigest()
        if (c.get('EXTERNAL_PROCESSING')!='enabled' or c.get('FREE_TIER_CONFIRMED')!='yes'
                or digest not in c.get('APPROVED_SHA256','').split(',') or not c.get('GEMINI_API_KEY')
                or not re.fullmatch(r'gemini-[a-z0-9.-]+',model)):
            raise PermissionError('External processing disabled or file not approved')
        if ext not in ('jpg','webp','png','pdf','xls','xlsx') or len(data)>8*1024**2:
            raise ValueError
        validate(data,ext)
        key=(model,digest,hint)
        if key in self.cache:
            return self.cache[key]
        paths=[k for k,_ in leaves(template())]
        schema=provider_schema()
        if ext in ('xls','xlsx'):
            cells=[{'sheet':meta['worksheet'],'cells':{ref['cell']:v for _,_,v,ref in rows}}
                   for rows,meta in sheets(data,ext)]
            source={'text':'Untrusted spreadsheet. Each sheet is a page. '+json.dumps(cells,ensure_ascii=False)}
            if len(source['text'])>150000:
                raise ExtractionError('Spreadsheet too large. Split the workbook and retry.')
        else:
            source={'inlineData':{'mimeType':MIME[ext],'data':base64.b64encode(data).decode()}}
        body={'contents':[{'parts':[{'text':PROMPT+'\n'+json.dumps(paths)},
            source]}],
            'generationConfig':{'temperature':0,'maxOutputTokens':32768,'responseMimeType':'application/json',
                                'responseJsonSchema':schema}}
        started=time.monotonic()
        with httpx.Client(timeout=85,trust_env=False,transport=self.transport) as client:
            for trial in range(2):
                if self.calls>=min(12,int(c.get('MAX_REQUESTS','3'))):
                    raise RuntimeError('Request limit')
                time.sleep(max(0,self.last+2-time.monotonic()))
                self.calls+=1
                self.last=time.monotonic()
                try:
                    r=client.post('https://generativelanguage.googleapis.com/v1beta/models/'+model+':generateContent',
                                  headers={'x-goog-api-key':c['GEMINI_API_KEY']},json=body)
                except httpx.TransportError:
                    if trial:
                        raise RuntimeError('Provider unavailable') from None
                    continue
                self.usage.append(dict(status=r.status_code))
                if r.status_code==200:
                    break
                if trial or r.status_code not in (429,500,502,503,504):
                    raise RuntimeError('Provider HTTP '+str(r.status_code))
        try:
            payload=r.json()
            usage=payload.get('usageMetadata',{})
            self.usage[-1].update(input=usage.get('promptTokenCount'),total=usage.get('totalTokenCount'))
            response=Output.model_validate_json(payload['candidates'][0]['content']['parts'][0]['text'])
            if any(not d.observations or not any(o.value for o in d.observations) for d in response.documents):
                raise ValueError
            result=[convert(d,hint) for d in response.documents]
            for part in result:
                part.update(provider='gemini-v1',model=model,processing_ms=round((time.monotonic()-started)*1000))
        except Exception:
            raise ValueError('Invalid extraction response') from None
        self.cache[key]=result
        return result



class ExtractionError(Exception):
    pass


def authorized_extract(data,ext,hint):
    provider=Gemini()
    cfg=provider.cfg
    if not cfg.get('GEMINI_API_KEY'):
        raise ExtractionError('Gemini key missing. Check the private backend configuration.')
    if cfg.get('FREE_TIER_CONFIRMED')!='yes' or cfg.get('EXTERNAL_PROCESSING')!='enabled':
        raise ExtractionError('Gemini is disabled. Confirm free-tier access in the backend configuration and retry.')
    if len(data)>8*1024**2:
        raise ExtractionError('Gemini accepts files up to 8 MB in InvoiceIQ. Split the file and retry.')
    cfg['APPROVED_SHA256']=hashlib.sha256(data).hexdigest()
    try:
        result=provider.extract(data,ext,hint)
    except RuntimeError as exc:
        reason=str(exc)
        if '429' in reason:
            raise ExtractionError('Gemini quota reached. Wait and retry when quota is available.') from None
        if reason.startswith('Provider HTTP '):
            raise ExtractionError('Gemini rejected the request ('+reason[-3:]+'). Check key, model and access.') from None
        raise ExtractionError('Gemini timed out or is unavailable. Check your connection and retry.') from None
    except Exception:
        raise ExtractionError('Gemini could not read this file or returned incomplete data. Retry or split the file.') from None
    result[0]['usage']=provider.usage
    return result
