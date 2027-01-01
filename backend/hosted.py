"""Single-process hosted reviewer demo. Requires a dedicated database and HTTPS origin."""
import os
import re
import secrets
from threading import Thread
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from app import auth
from app.db.session import configured
from app.db.v1 import membership, workspace
from app.repository import provision
from app.reconciliation.engine import DEFAULT
from app.extraction.jobs import worker


class FrontendFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if path in ('.', '', 'index.html', '/'):
            response.headers['Cache-Control'] = 'no-store'
        return response


def build(static='public', start_worker=True):
    origin=os.environ['IQ_PUBLIC_ORIGIN'].rstrip('/')
    if not re.fullmatch(r'https://[a-zA-Z0-9.-]+',origin) or auth.local_member:
        raise RuntimeError('Set IQ_PUBLIC_ORIGIN to the exact HTTPS site origin')
    if os.environ.get('IQ_DEMO_DATABASE')!='dedicated':
        raise RuntimeError('Use a separate demo database')
    auth.origins[:]=[origin]
    from app.main import app
    command.upgrade(Config('alembic.ini'),'head')
    with configured().begin() as conn:
        existing=conn.execute(select(workspace.c.id)).scalars().all()
        if not existing:
            wid=provision(conn,'InvoiceIQ reviewer demo',{r:secrets.token_urlsafe(32) for r in ('reviewer','approver')},dict(DEFAULT,minimum_mode=2))
            member=conn.scalar(select(membership.c.id).where(membership.c.workspace_id==wid,membership.c.role=='reviewer'))
            auth.provision_login(conn,member,'reviewer',os.environ['IQ_REVIEW_PASSWORD'])
        elif len(existing)!=1 or not conn.scalar(select(auth.accounts.c.id).where(auth.accounts.c.username=='reviewer')):
            raise RuntimeError('Unexpected demo database contents')
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=[origin[8:]])
    app.mount('/',FrontendFiles(directory=static,html=True),name='frontend')
    if start_worker:
        Thread(target=worker,daemon=True).start()
    return app


if __name__=='__main__':
    import uvicorn
    uvicorn.run(build(),host='0.0.0.0',port=int(os.getenv('PORT','8000')),access_log=False,proxy_headers=False)
