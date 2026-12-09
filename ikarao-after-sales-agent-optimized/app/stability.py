"""Local-only operational checks. No message data, endpoints or credentials in alerts."""
import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from fastapi import HTTPException

log=logging.getLogger('ikarao.stability')
_alerts={}
_guard=threading.Lock()
_pulse={}
_tasks={}
_started=0.
background=contextvars.ContextVar('background_ai',default=False)


def feishu_payload(code,count):
    """Reserved formatter. No transport, credentials, polling or delivery."""
    return {'code':code,'count':count}


def alert(code):
    from app.mailboxes import current
    box=current.get()
    key=(box.box['id'] if box else 'default',code)
    if not re.fullmatch('[a-z_]{2,48}',code):
        return
    now=time.time()
    with _guard:
        item=_alerts.setdefault(key,dict(code=code,count=0,first_at=now,last_at=now,notified=0))
        item.update(count=item['count']+1,last_at=now)
        if len(_alerts)>512:
            _alerts.pop(next(iter(_alerts)))
        if now-item['notified']<300:return
        item['notified']=now
    log.warning('Operational alert %s',code)


def alerts():
    with _guard:
        return [dict(mailbox_id=k[0],**{a:b for a,b in v.items() if a!='notified'}) for k,v in _alerts.items()]


def beat(name):
    _pulse[name]=time.monotonic()


def watch(**tasks):
    global _started
    _started=time.monotonic()
    _tasks.clear()
    _pulse.clear()
    for name,task in tasks.items():
        if task:
            _tasks[name]=task
            beat(name)


def paths(settings,box):
    from app.mailboxes import paths as queue_paths
    op,state=queue_paths(box)
    history=Path(os.getenv('REVIEW_DB_PATH') or Path(settings.operations_db_path).with_name('review-history.db'))
    if box['id']!='default':
        history=history.with_name('review-history-'+box['id']+'.db')
    return op,state,history


def warm():
    from app import main,mailboxes,mail_sync
    from app.review_archive import ReviewArchive
    from app.mail_archive import MailArchive
    s=main.base_settings()
    if s.state_backend!='sqlite':return
    boxes=mailboxes.all_boxes()
    from app.workbench_features import FeatureStore
    mirror=mail_sync.store()
    FeatureStore(Path(os.getenv('REVIEW_DB_PATH') or s.operations_db_path).with_name('workbench-features.db'),s.support_email)
    for box in boxes:
        if not box['enabled']:continue
        try:
            op,state,history=paths(s,box)
            mailboxes.operations(box)
            if box['id']=='default':main.get_state_store()
            else:main.mailbox_state(state)
            ReviewArchive(history,box['email'])
            MailArchive(mirror.path,box['email'])
        except Exception:
            alert('schema_failed')


@contextlib.contextmanager
def probe(path,table):
    p=Path(path).resolve()
    if not p.stat().st_mode & 0o222 or not p.parent.stat().st_mode & 0o222:
        raise OSError('read_only')
    with contextlib.closing(sqlite3.connect(p.as_uri()+'?mode=rw',uri=True,timeout=.08)) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone()
        yield db
        db.rollback()


async def require_history():
    from app.review_routes import archive
    def check():
        with probe(archive().path,'review_events'):pass
    try:
        await asyncio.wait_for(asyncio.to_thread(check),1)
    except Exception:
        alert('history_unavailable')
        raise HTTPException(503,'审核记录暂不可用，请稍后重试。') from None


def checks():
    from app import main,mailboxes
    s=main.base_settings()
    now=time.monotonic()
    healthy={k:True for k in ('databases','worker','sync','queue','disk')}
    if s.worker_enabled:
        healthy['worker']=all(k in _tasks and not _tasks[k].done() and now-_pulse.get(k,0)<limit
                              for k,limit in [('worker',450),('scheduler',90),('sync',240),('profiles',240),('maintenance',180)] if k!='maintenance' or s.state_backend=='sqlite')
    degraded=False
    if s.state_backend=='sqlite':
        root=Path(s.operations_db_path).parent
        users=Path(os.getenv('REVIEW_DB_PATH') or s.operations_db_path).with_name('workbench-users.db')
        mirror=os.getenv('MAIL_ARCHIVE_DB_PATH') or root/'mail-archive.db'
        with probe(users,'users') as db:
            db.row_factory=sqlite3.Row
            boxes=[mailboxes.load(db,'default')]+[mailboxes.unpack(r) for r in db.execute("SELECT * FROM mailboxes WHERE id!='default'")]
        with probe(users.with_name('workbench-features.db'),'send_previews'):pass
        with probe(mirror,'mail_threads') as db:
            for box in boxes:
                if not box['enabled']:continue
                row=db.execute('SELECT state FROM mail_sync WHERE mailbox=?',(box['email'],)).fetchone()
                val=json.loads(row[0]) if row else {}
                if db.execute('SELECT 1 FROM mail_repair WHERE mailbox=? LIMIT 1',(box['email'],)).fetchone():
                    degraded=True
                if box['invalid'] or val.get('error') or val.get('older_error'):degraded=True
                if s.worker_enabled and os.getenv('MAIL_SYNC_ENABLED','').lower()=='true':
                    if box['invalid'] or (now-_started>180 and time.time()-val.get('last_success',0)>900):
                        healthy['sync']=False
        for box in boxes:
            if not box['enabled']:continue
            op,state,history=paths(s,box)
            with probe(history,'review_events'):pass
            with probe(state,'processed_messages'):pass
            with probe(op,'operations') as db:
                overdue=db.execute("""SELECT 1 FROM operations WHERE kind='job' AND
                    ((json_extract(data,'$.status')='queued' AND json_extract(data,'$.available_at')<?)
                    OR (json_extract(data,'$.status')='running' AND json_extract(data,'$.lease_until')<?)) LIMIT 1""",
                    (time.time()-900,time.time()-120)).fetchone()
                if overdue:healthy['queue']=False
        for folder in {root,Path(mirror).parent,users.parent,Path(s.sqlite_db_path).parent}:
            from app.storage_budget import disk_state
            disk=disk_state(folder)
            if disk['level']!='normal':
                degraded=True
                alert('disk_'+disk['level'])
            if disk['level']=='critical' or disk['free_bytes']<=disk['reserve_bytes']:
                healthy['disk']=False
    return healthy,degraded or any(c.until>now for c in list(_circuits.values()))


async def readiness():
    try:
        status,degraded=await asyncio.wait_for(asyncio.to_thread(checks),1.5)
    except Exception:
        status={k:False for k in ('databases','worker','sync','queue','disk')}
        degraded=True
    for key,val in status.items():
        if not val:alert(key+'_unready')
    ok=all(status.values())
    return dict(status='ready' if ok else 'not_ready',checks=status,degraded=degraded or not ok)


async def maintenance():
    while True:
        beat('maintenance')
        try:
            from app.storage_budget import sweep_cache
            await asyncio.to_thread(sweep_cache)
        except Exception:alert('cache_sweep_failed')
        try:
            from app import mailboxes,feature_routes
            await mailboxes.each(feature_routes.sweep_staged)
        except Exception:alert('upload_sweep_failed')
        await readiness()
        await asyncio.sleep(60)


class Capacity:
    """Shared per-loop admission. Background cannot consume the last foreground slot."""
    def __init__(self,limit):
        self.limit=limit
        self.busy=self.waiting=0
        self.condition=asyncio.Condition()

    @contextlib.asynccontextmanager
    async def slot(self,low):
        async with self.condition:
            if not low:self.waiting+=1
            try:
                async with asyncio.timeout(90):
                    await self.condition.wait_for(lambda:self.busy<self.limit-int(low) and (not low or not self.waiting))
                self.busy+=1
            finally:
                if not low:self.waiting-=1
                self.condition.notify_all()
        try:yield
        finally:
            async with self.condition:
                self.busy-=1
                self.condition.notify_all()


def pool(name,limit):
    loop=asyncio.get_running_loop()
    attr='_ikarao_'+name
    if not hasattr(loop,attr):setattr(loop,attr,Capacity(limit))
    return getattr(loop,attr)


class Circuit:
    failures=0
    until=0.
    probing=False


_circuits={}


def guarded(fn):
    @functools.wraps(fn)
    async def run(provider,*args,**kwargs):
        key=(provider.provider_name,getattr(provider,'model',''),getattr(provider,'endpoint_url',''))
        circuit=_circuits.setdefault(key,Circuit())
        async with pool('ai',4).slot(background.get()):
            with _guard:
                if circuit.until>time.monotonic() or circuit.probing:
                    raise RuntimeError('ai_temporarily_unavailable')
                was_probe=circuit.probing=bool(circuit.until)
            try:
                async with asyncio.timeout(150):
                    value=await fn(provider,*args,**kwargs)
            except Exception as exc:
                status=getattr(getattr(exc,'response',None),'status_code',None)
                if status not in (400,404,422) and not isinstance(exc,(ValueError,TypeError)):
                    with _guard:
                        circuit.failures+=1
                        if circuit.failures>=3:
                            circuit.until=time.monotonic()+60
                    if circuit.until:alert('ai_circuit_open')
                raise
            else:
                with _guard:
                    if was_probe or not circuit.until:
                        circuit.failures=0
                        circuit.until=0
                return value
            finally:
                if was_probe:
                    with _guard:circuit.probing=False
    return run
