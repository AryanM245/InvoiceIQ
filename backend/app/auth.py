"""Browser sessions bind to a provisioned membership. No browser role selection."""
import hashlib
import secrets
import time
from getpass import getpass
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter,Depends,HTTPException,Request,Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel,Field,SecretStr
from sqlalchemy import select,delete,update,or_
from .db.v1 import membership,workspace
from .db.v4 import accounts,sessions
from .db.session import configured

router=APIRouter()
origins=['http://127.0.0.1:5173','http://localhost:5173']
hasher=PasswordHasher()
dummy=hasher.hash(secrets.token_hex(32))
cookie='iq_session'
lifetime=8*3600
idle=1800

class Credentials(BaseModel):
    username:str=Field(min_length=1,max_length=100)
    password:SecretStr=Field(min_length=1,max_length=256)


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def browser(request):
    if request.headers.get('x-invoiceiq')!='1' or (
            request.method!='GET' and request.headers.get('origin') not in origins):
        raise HTTPException(403,'Invalid request origin')


local_member=None
local_cookie='iq_local'
local_token=secrets.token_urlsafe(32)


def start_local():
    global local_member
    from .repository import provision
    from .reconciliation.engine import DEFAULT
    with configured().begin() as conn:
        if not conn.scalar(select(workspace.c.id)):
            provision(conn,'My workspace',{r:secrets.token_urlsafe(32) for r in ('reviewer','approver')},
                      dict(DEFAULT,minimum_mode=2))
        local_member=conn.execute(select(membership.c.id.label('member'),membership.c.workspace_id)
            .where(membership.c.role=='reviewer').order_by(membership.c.workspace_id,membership.c.id)).first()
        if not local_member:
            raise RuntimeError('Missing reviewer')


def local_browser(request):
    browser(request)
    if (not request.client or request.client.host!='127.0.0.1'
            or request.headers.get('host') not in ('127.0.0.1:8000','localhost:8000')
            or request.headers.get('origin') not in origins):
        raise HTTPException(403,'Local browser only')


def session(conn,request):
    browser(request)
    now=int(time.time())
    if local_member and local_cookie in request.cookies:
        local_browser(request)
        if not secrets.compare_digest(request.cookies[local_cookie].encode(),local_token.encode()):
            raise HTTPException(401)
        return local_member
    token=request.cookies.get(cookie,'')
    row=conn.execute(select(sessions.c.id,membership.c.id.label('member'),membership.c.workspace_id)
        .select_from(sessions.join(accounts).join(membership,accounts.c.member==membership.c.id))
        .where(sessions.c.fingerprint==fingerprint(token),sessions.c.expires>now,sessions.c.idle>now)).first()
    if not row:
        raise HTTPException(401,'Sign in again')
    conn.execute(update(sessions).where(sessions.c.id==row.id).values(idle=now+idle))
    return row


def provision_login(conn,member,username,password):
    username=username.strip().casefold()
    if not 1<=len(username)<=100 or not 12<=len(password)<=256 or not password.strip():
        raise ValueError('Use a username and a password of 12 to 256 characters')
    account=conn.execute(select(accounts).where(accounts.c.member==member).with_for_update()).first()
    values=dict(username=username,password_hash=hasher.hash(password),failures=0,locked_until=0)
    if account:
        conn.execute(delete(sessions).where(sessions.c.account==account.id))
        conn.execute(update(accounts).where(accounts.c.id==account.id).values(**values))
    else:
        conn.execute(accounts.insert().values(member=member,**values))


def setup():
    with configured().connect() as conn:
        rows=conn.execute(select(membership.c.id,workspace.c.name,membership.c.role,accounts.c.username)
            .select_from(membership.join(workspace).outerjoin(accounts,accounts.c.member==membership.c.id))
            .order_by(workspace.c.name,membership.c.role,membership.c.id)).all()
    for i,r in enumerate(rows,1):
        print(i,r.name,r.role,r.username or '(no login yet)')
    if not rows:
        from .repository import provision
        from .reconciliation.engine import DEFAULT
        name=input('Name your first workspace: ').strip()
        if not name:
            return
        with configured().begin() as conn:
            provision(conn,name,{role:secrets.token_urlsafe(32) for role in ('reviewer','approver')},
                      dict(DEFAULT,minimum_mode=2))
        return setup()
    choice=int(input('Membership number: '))
    if not 1<=choice<=len(rows):
        return
    row=rows[choice-1]
    if row.username and input('Reset password and revoke active sessions? Type RESET: ')!='RESET':
        return
    username=row.username or input('Username: ')
    password=getpass('Password (at least 12 characters): ')
    if password!=getpass('Repeat password: '):
        raise ValueError('Passwords differ')
    with configured().begin() as conn:
        provision_login(conn,row.id,username,password)
    print('Sign-in ready.')


@router.post('/login')
def login(body:Credentials,request:Request,response:Response,engine=Depends(configured)):
    browser(request)
    now=int(time.time())
    with engine.begin() as conn:
        account=conn.execute(select(accounts).where(accounts.c.username==body.username.strip().casefold())
                             .with_for_update()).first()
        if account and account.locked_until>now:
            return JSONResponse({'detail':'Try again later'},429)
        try:
            hasher.verify(account.password_hash if account else dummy,body.password.get_secret_value())
        except VerificationError:
            if account:
                count=account.failures+1
                conn.execute(update(accounts).where(accounts.c.id==account.id).values(
                    failures=count%5,locked_until=now+300 if count>=5 else 0))
            return JSONResponse({'detail':'Check your username and password'},401)
        if not account:
            raise HTTPException(401)
        conn.execute(update(accounts).where(accounts.c.id==account.id).values(failures=0,locked_until=0))
        conn.execute(delete(sessions).where(or_(sessions.c.expires<=now,sessions.c.idle<=now,
            sessions.c.fingerprint==fingerprint(request.cookies.get(cookie,'')))))
        token=secrets.token_urlsafe(32)
        conn.execute(sessions.insert().values(account=account.id,fingerprint=fingerprint(token),
                                              expires=now+lifetime,idle=now+idle))
        wid=conn.scalar(select(membership.c.workspace_id).where(membership.c.id==account.member))
    response.set_cookie(cookie,token,httponly=True,samesite='strict',secure=request.url.scheme=='https' or any(o.startswith('https://') for o in origins),
                        path='/',max_age=lifetime)
    response.headers['Cache-Control']='no-store'
    return {'workspace':wid}


@router.get('/session')
def restore(request:Request,response:Response,engine=Depends(configured)):
    response.headers['Cache-Control']='no-store'
    if local_member:
        local_browser(request)
        response.set_cookie(local_cookie,local_token,httponly=True,samesite='strict',path='/workspaces')
        return {'workspace':local_member.workspace_id,'local':True}
    with engine.begin() as conn:
        return {'workspace':session(conn,request).workspace_id}


@router.post('/logout')
def logout(request:Request,response:Response,engine=Depends(configured)):
    browser(request)
    with engine.begin() as conn:
        conn.execute(delete(sessions).where(sessions.c.fingerprint==fingerprint(request.cookies.get(cookie,''))))
    response.delete_cookie(cookie,path='/',httponly=True,samesite='strict')
    return {'signed_out':True}

