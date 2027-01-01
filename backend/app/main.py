from uuid import UUID
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text
from fastapi import Query
from fastapi.middleware.cors import CORSMiddleware
from .views import records, audit_rows, WorkspacePage
from .schemas import Intake, Match, Decision
from .repository import Ledger, Conflict, Denied
from .services import match, decide
from .db.session import configured
from .db import v1 as m

app=FastAPI(title='InvoiceIQ structured ledger',version='0.1')
from .auth import router,session,origins,cookie
app.include_router(router)
auth=HTTPBearer(auto_error=False)
app.add_middleware(CORSMiddleware,allow_origins=origins,allow_credentials=True,
                   allow_methods=['GET','POST'],allow_headers=['Authorization','Content-Type','X-File-Name','X-InvoiceIQ'])


@app.exception_handler(RequestValidationError)
async def invalid_request(request,exc):
    return JSONResponse(status_code=422,content={'detail':'Invalid request structure'})


def ledger(workspace:UUID,request:Request,credentials:HTTPAuthorizationCredentials=Depends(auth),engine=Depends(configured)):
    try:
        with engine.begin() as conn:
            if credentials:
                yield Ledger(conn,workspace,credentials.credentials,write=request.method!='GET')
            else:
                if cookie not in request.cookies and not request.headers.get('x-invoiceiq'):
                    raise Denied()
                current=session(conn,request)
                if current.workspace_id!=workspace:
                    raise Denied()
                yield Ledger(conn,workspace,None,write=request.method!='GET',session_member=current.member)
    except Denied:
        raise HTTPException(403,'Workspace or role denied')
    except (Conflict,IntegrityError):
        raise HTTPException(409,'Conflicting, blocked or stale operation')
    except (ValueError,TypeError,KeyError,AttributeError):
        raise HTTPException(422,'Unsupported or incomplete document')


@app.get('/health')
def health():
    return {'status':'up'}


@app.get('/ready')
def ready(engine=Depends(configured)):
    try:
        with engine.connect() as conn:
            if conn.scalar(text('SELECT version_num FROM alembic_version'))=='0004':
                return {'status':'ready'}
    except Exception:
        pass
    raise HTTPException(503,'Database unavailable or migration pending')


prefix='/workspaces/{workspace}'


@app.get(prefix+'/records',response_model=WorkspacePage)
def get_records(offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=100),kind:str='',q:str='',db=Depends(ledger)):
    return records(db,offset,limit,kind,q)


@app.post(prefix+'/documents')
def intake(command:Intake,db=Depends(ledger)):
    return db.intake(command)


@app.post(prefix+'/matches')
def reconcile_bill(command:Match,db=Depends(ledger)):
    return match(db,command)


@app.get(prefix+'/matches/{run_id}')
def read_match(run_id:UUID,db=Depends(ledger)):
    row=db.one(m.run,id=run_id)
    if not row:
        raise HTTPException(404,'Run not found')
    return row['result']


@app.post(prefix+'/decisions')
def decision(command:Decision,db=Depends(ledger)):
    return decide(db,command)


@app.get(prefix+'/audit')
def audit(offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=100),db=Depends(ledger)):
    return audit_rows(db,offset,limit)


from .projects import Project, projects, store_project
from .intake_sets import Draft, list_sets, save_set, order_details


@app.get(prefix+'/sets')
def drafts(db=Depends(ledger)):
    return [x for x in list_sets(db) if not x.get('name')]


@app.get(prefix+'/projects')
def get_projects(db=Depends(ledger)):
    return projects(db)


@app.post(prefix+'/projects')
def write_project(command:Project,db=Depends(ledger)):
    try:
        return store_project(db,command)
    except Conflict as exc:
        raise HTTPException(409,str(exc))


@app.post(prefix+'/sets')
def save_draft(command:Draft,db=Depends(ledger)):
    try:
        return save_set(db,command)
    except Conflict as exc:
        raise HTTPException(409,str(exc))


@app.get(prefix+'/order-summary')
def summary(key:str,db=Depends(ledger)):
    return order_details(db,key)


from fastapi import Response
from .extraction import jobs
from .extraction.readers import LIMIT,MIME

file_route=prefix+'/projects/{pid}/files'


@app.get(file_route)
def project_files(pid:UUID,db=Depends(ledger)):
    return jobs.describe(db,pid)


@app.post(file_route)
async def upload_file(pid:UUID,request:Request,hint:str,db=Depends(ledger),consent:bool=False):
    from urllib.parse import unquote
    name=unquote(request.headers.get('X-File-Name',''))
    from starlette.concurrency import run_in_threadpool
    from zipfile import BadZipFile
    from PIL.Image import DecompressionBombError
    jobs.project(db,pid,True)
    data=bytearray()
    async for chunk in request.stream():
        if len(data)+len(chunk)>LIMIT:
            raise HTTPException(413,'File exceeds 20 MB')
        data.extend(chunk)
    try:
        return await run_in_threadpool(jobs.upload,db,pid,name,hint,bytes(data),consent)
    except Conflict as exc:
        raise HTTPException(409,str(exc))
    except (BadZipFile,OSError,ValueError,DecompressionBombError,SyntaxError):
        raise HTTPException(422,'Unsupported or damaged document')


@app.get(file_route+'/{uid}')
def original(pid:UUID,uid:UUID,db=Depends(ledger)):
    row=jobs.get_file(db,pid,uid)
    return Response(jobs.store.read(row),media_type=MIME[row.ext],headers={
        'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
        'Content-Disposition':'attachment; filename="original.'+row.ext+'"',
        'Content-Security-Policy':"sandbox; default-src 'none'"})


@app.post(file_route+'/{uid}/process')
def process_file(pid:UUID,uid:UUID,db=Depends(ledger),consent:bool=False):
    return jobs.queue(db,pid,uid,consent)


@app.post(file_route+'/{uid}/remove')
def remove_file(pid:UUID,uid:UUID,db=Depends(ledger)):
    if jobs.get_file(db,pid,uid).lease:
        raise HTTPException(409,'Wait for processing to finish')
    return jobs.reprocess(db,pid,uid,remove=True)


@app.post(file_route+'/{uid}/reprocess')
def reprocess_file(pid:UUID,uid:UUID,db=Depends(ledger),consent:bool=False):
    return jobs.reprocess(db,pid,uid,consent=consent)


@app.get(prefix+'/processing')
def processing(db=Depends(ledger)):
    return {'available':jobs.healthy(db.db)}

from . import ivy


@app.get(file_route+'/{uid}/workbook')
def workbook_preview(pid:UUID,uid:UUID,response:Response,db=Depends(ledger)):
    row=jobs.get_file(db,pid,uid)
    if row.status=='Removed':
        raise HTTPException(404,'File removed')
    response.headers['Cache-Control']='private, no-store'
    try:
        return ivy.workbook(jobs.store.read(row),row.ext)
    except Exception:
        raise HTTPException(422,'Unable to preview this workbook') from None


@app.post(prefix+'/projects/{pid}/ivy')
def ask_ivy(pid:UUID,workspace:UUID,body:ivy.Question,request:Request,response:Response,
            engine=Depends(configured)):
    if not body.consent or not body.question.strip():
        raise HTTPException(422,'Confirm sharing and enter a question.')
    # Finish the session write before waiting on the external service.
    with engine.begin() as conn:
        user=session(conn,request)
        if user.workspace_id!=workspace:
            raise HTTPException(403,'Workspace access denied')
        try:
            db=Ledger(conn,workspace,None,write=False,session_member=user.member)
            payload=ivy.match_context(db,pid,body.version) if body.match_items else ivy.context(db,pid)
        except Denied:
            raise HTTPException(404,'Project unavailable')
    response.headers['Cache-Control']='private, no-store'
    return ivy.answer(body,payload)


@app.get(prefix+'/projects/{pid}/item-options')
def item_options(pid:UUID,version:int,response:Response,db=Depends(ledger)):
    import json
    from .core_comparison import item_name
    data=json.loads(ivy.match_context(db,pid,version))
    response.headers['Cache-Control']='private, no-store'
    def label(l):
        return item_name(l) or l.get('item_code') or 'Unnamed item'
    return dict(order=[dict(po=l['po'],name=label(l)) for l in data['order']],
                items=[dict(invoice=l['invoice'],line=l['line'],current=l['current'],
                            name=label(l),document=l['document']) for l in data['items']])
