"""One durable work row per immutable original. Workers claim with short transactions."""
import hashlib, re, time, os, sys, subprocess, json
from uuid import UUID,uuid4
from pathlib import Path
from typing import Protocol
from sqlalchemy import select, or_, update,func
from .readers import validate
from .contract import plain
from .pipeline import CORE
from ..db.v3 import files,sets
from ..db.v4 import heartbeat
from ..db.session import configured
from ..repository import Conflict, Denied
from ..projects import invalidate


class Store(Protocol):
    def put(self,wid:UUID,uid:UUID,data:bytes)->None: ...
    def read(self,row)->bytes: ...


class LocalStore:
    def __init__(self,root=None):
        self.root=Path(root or Path(__file__).resolve().parents[2]/'.local'/'originals').resolve()

    def path(self,wid,uid):
        path=self.root/UUID(str(wid)).hex/UUID(str(uid)).hex
        if not path.resolve().is_relative_to(self.root) or path.is_symlink():
            raise ValueError
        return path

    def put(self,wid,uid,data):
        path=self.path(wid,uid)
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with path.open('xb') as f:
            os.chmod(path,0o600)
            f.write(data)

    def read(self,row):
        data=self.path(row.workspace_id,row.id).read_bytes()
        if hashlib.sha256(data).hexdigest()!=row.sha256:
            raise ValueError
        return data


store:Store=LocalStore()


def project(db,pid,write=False):
    row=db.one(sets,id=pid)
    if not row or not row['content'].get('name'):
        raise Denied
    if write:
        db.require('reviewer')
        if row['content'].get('archived'):
            raise Conflict('Restore project first')
    return row


def queued(db,pid,uid,consent):
    if consent:
        db.event('file.gemini_authorized',None,project=str(pid),file=str(uid))
        return 'Gemini Queued'
    return 'Queued'


def upload(db,pid,name,hint,data,consent=False):
    p=project(db,pid,True)
    if hint not in (*CORE,'unknown') or not re.fullmatch(r'[\w .()&+-]{1,160}',name) or '..' in name:
        raise ValueError
    ext=name.rsplit('.',1)[-1].lower()
    ext='jpg' if ext=='jpeg' else ext
    try:
        validate(data,ext)
    except OSError:
        raise ValueError('Invalid file content') from None
    digest=hashlib.sha256(data).hexdigest()
    previous=db.one(files,sha256=digest)
    if previous and (previous['project_id']!=pid or previous['status']!='Removed'):
        raise Conflict('Duplicate upload in workspace')
    if db.db.scalar(db.query(files,project_id=pid).with_only_columns(func.count(files.c.id)))>=100:
        raise Conflict('File limit reached')
    if previous:
        uid=previous['id']
        db.update(files,uid,status=queued(db,pid,uid,consent),result=None,attempt=0,hint=hint,error=None)
    else:
        uid=uuid4()
        db.insert(files,id=uid,project_id=pid,name=name,hint=hint,ext=ext,size=len(data),
                  sha256=digest,author_id=db.actor,status=queued(db,pid,uid,consent))
    content=dict(p['content'],status='draft',version=p['version']+1,step=0)
    invalidate(db,content['slots'],db.current())
    db.update(sets,pid,version=content['version'],content=content,updated_at=func.now())
    db.event('file.uploaded',None,project=str(pid),file=str(uid))
    if not previous:
        store.put(db.wid,uid,data)
    db.event('file.queued',None,project=str(pid),file=str(uid))
    return dict(id=uid)


def get_file(db,pid,uid):
    project(db,pid)
    row=db.db.execute(db.query(files,project_id=pid,id=uid)).first()
    if not row:
        raise Denied
    return row


def queue(db,pid,uid,consent=False):
    project(db,pid,True)
    row=get_file(db,pid,uid)
    if row.status=='Queued':
        return {'status':'Queued'}
    if row.status not in ('Uploaded','Failed') or row.attempt>=5:
        raise Conflict('Cannot queue this file')
    db.update(files,uid,status=queued(db,pid,uid,consent),error=None,lease=None)
    db.event('file.queued',None,project=str(pid),file=str(uid))
    return {'status':'Queued'}


def describe(db,pid):
    p=project(db,pid)
    verified={x.get('source') for x in p['content']['slots'] if x['checked']}
    result=[]
    for row in db.db.execute(db.query(files,project_id=pid).where(files.c.status!='Removed').order_by(files.c.created_at)):
        parts=[dict(x,values=plain(x['fields'])) for x in row.result or []]
        done=parts and all(f'{row.id}:{i}' in verified for i in range(len(parts)))
        result.append(dict(id=row.id,name=row.name,hint=row.hint,error=row.error,
                           status='Verified' if done else row.status.removeprefix('Gemini '),parts=parts))
    return result


def sandbox(data,ext,hint,stage):
    env={k:v for k,v in os.environ.items() if k.upper() in {
        'PATH','SYSTEMROOT','TEMP','TMP','USERPROFILE','LOCALAPPDATA','WINDIR','PATHEXT','PSMODULEPATH','HOME','LANG','SYSTEMDRIVE'}}
    proc=subprocess.Popen([sys.executable,'-B','-m','app.extraction.parse_file',ext,hint],
        cwd=Path(__file__).resolve().parents[2],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    import threading
    timer=threading.Timer(180,proc.kill)
    timer.start()
    try:
        proc.stdin.write(data)
        proc.stdin.close()
        for line in proc.stdout:
            if len(line)>16*1024*1024:
                raise ValueError
            message=json.loads(line)
            if isinstance(message,list):
                return message
            if message in ('Extracting','Validating'):
                stage(message)
        raise RuntimeError
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def once(engine,process=sandbox):
    now=int(time.time())
    with engine.begin() as conn:
        row=conn.execute(select(files).where(or_(files.c.status.in_(['Queued','Gemini Queued']),files.c.lease<now))
                         .order_by(files.c.created_at).with_for_update(skip_locked=True).limit(1)).first()
        if not row:
            return False
        if row.attempt>=5:
            conn.execute(update(files).where(files.c.id==row.id).values(status='Failed',lease=None,error='Retry limit reached'))
            return True
        cloud=row.status.startswith('Gemini ')
        conn.execute(update(files).where(files.c.id==row.id).values(status='Gemini Extracting' if cloud else 'Classifying',lease=now+240,attempt=row.attempt+1))
    def stage(status,**values):
        with engine.begin() as conn:
            conn.execute(update(files).where(files.c.id==row.id,files.c.attempt==row.attempt+1).values(status=status,**values))
    try:
        data=store.read(row)
        if cloud:
            from .gemini import authorized_extract,ExtractionError
            try:
                parts=authorized_extract(data,row.ext,row.hint)
            except ExtractionError as exc:
                stage('Failed',lease=None,error=str(exc))
                return True
        else:
            parts=process(data,row.ext,row.hint,stage)
        if not parts:
            raise ValueError
        stage('Awaiting Verification',lease=None,result=parts)
    except Exception:
        stage('Failed',lease=None,error='Check file readability and installed readers, then retry.')
    return True


def pulse(engine):
    with engine.begin() as conn:
        if not conn.execute(heartbeat.update().where(heartbeat.c.id=='local').values(seen=int(time.time()))).rowcount:
            conn.execute(heartbeat.insert().values(id='local',seen=int(time.time())))


def healthy(conn):
    seen=conn.scalar(select(heartbeat.c.seen).where(heartbeat.c.id=='local'))
    return bool(seen and seen>time.time()-25)


def worker():
    engine=configured()
    from threading import Thread,Event
    stopped=Event()
    def signal():
        while not stopped.is_set():
            try:
                pulse(engine)
            except Exception:
                pass
            stopped.wait(5)
    Thread(target=signal,daemon=True).start()
    try:
        while True:
            if not once(engine):
                time.sleep(1)
    finally:
        stopped.set()



def reprocess(db,pid,uid,*,remove=False,consent=False):
    p=project(db,pid,True)
    row=get_file(db,pid,uid)
    if row.status!='Awaiting Verification' and not remove:
        raise Conflict('Extraction must finish first')
    content=dict(p['content'])
    previous=[x for x in content['slots'] if (x.get('source') or '').startswith(str(uid)+':')]
    if any(x.get('key') for x in previous):
        raise Conflict('Use a verified revision for posted documents')
    invalidate(db,content['slots'],db.current())
    content['slots']=[x for x in content['slots'] if x not in previous]
    version=p['version']+1
    content.update(version=version,status='draft',step=0)
    from datetime import datetime,timezone
    content['activity']=[*content.get('activity',[]),dict(at=datetime.now(timezone.utc).isoformat(),
        actor=str(db.actor),action='Removed' if remove else 'Reprocessed',name=content['name'],runs={},changes=previous)]
    db.event('file.removed' if remove else 'file.reprocessed',None,project=str(pid),file=str(uid),prior=row.result,version=version)
    db.update(sets,pid,content=content,version=version,updated_at=func.now())
    if remove:
        db.update(files,uid,status='Removed')
        return {'status':'Removed'}
    db.update(files,uid,status=queued(db,pid,uid,consent),result=None,error=None,attempt=0,lease=None)
    return {'status':'Queued'}
