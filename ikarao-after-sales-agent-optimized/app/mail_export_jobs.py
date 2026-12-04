"""Bounded, private export work for the single-process shared-mailbox workbench."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import uuid

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from app.mail_export import decode_rows,selected_rows,snapshot_rows,write_export

_workers=ThreadPoolExecutor(max_workers=2,thread_name_prefix='mail-export')
_lock=threading.Lock()
_jobs={}
_counts=OrderedDict()
_ttl=1200


def count_snapshot(archive,state,q,scope,mode):
    messages=threads=0
    previous=None
    with archive.connection() as db:
        db.execute('BEGIN')
        for tid,updated,selected in snapshot_rows(archive,db,state,q,scope,keys=True):
            key=(archive.path,archive.mailbox,tid,updated,selected)
            with _lock:
                tally=_counts.get(key)
                if tally is not None:_counts.move_to_end(key)
            if tally is None:
                source=db.execute('''SELECT t.snapshot,r.value FROM mail_threads t LEFT JOIN mail_raw r
                    ON r.mailbox=t.mailbox AND r.id=t.id WHERE t.mailbox=? AND t.id=?''',(archive.mailbox,tid)).fetchone()
                rows=decode_rows(archive,tid,*source) if source else []
                tally={kind:len(selected_rows(rows,selected,kind,tid)) for kind in ('messages','conversations')}
                with _lock:
                    _counts[key]=tally
                    if len(_counts)>60000:_counts.popitem(last=False)
            count=tally[mode]
            messages+=count
            if count and previous!=tid:
                previous=tid;threads+=1
    return threads,messages


def archive_stamp(archive):
    with archive.connection() as db:
        a=db.execute('SELECT count(*),max(updated) FROM mail_threads WHERE mailbox=?',(archive.mailbox,)).fetchone()
        b=db.execute('SELECT max(updated_at) FROM mail_dispositions WHERE mailbox=?',(archive.mailbox,)).fetchone()
    return (*a,*b)


def expire(key):
    with _lock:
        job=_jobs.pop(key,None)
    if job and job['folder']:job['folder'].cleanup()


def start(archive,owner,filters,*,count=False):
    marker=archive_stamp(archive)
    identity=(archive.path,archive.mailbox,owner,count,tuple(filters),marker)
    with _lock:
        for key,job in _jobs.items():
            if (job['identity']==identity and job['status']!='failed') or (
                    job['identity'][:-1]==identity[:-1] and job['status']=='preparing'):
                return key
        # Include finished downloads in the cap so many distinct searches cannot
        # retain unbounded private workbooks. Existing files remain downloadable.
        retained=sum(j['owner']==owner and not j['count'] and j['status']!='failed' for j in _jobs.values())
        if not count and retained>=8:
            raise HTTPException(429,detail='当前账号有多个尚未过期的导出，请稍后再试。')
        active=[j for j in _jobs.values() if j['status']=='preparing']
        if len(active)>=6 or sum(j['owner']==owner for j in active)>=3:
            raise HTTPException(429,detail='已有导出或计数正在处理，请稍后再试。')
        key=uuid.uuid4().hex
        folder=None if count else tempfile.TemporaryDirectory(prefix='ikarao-export-')
        job={'identity':identity,'owner':owner,'mailbox':archive.mailbox,'folder':folder,
             'status':'preparing','count':count,'mode':filters[-1],'created':time.time()}
        _jobs[key]=job
    def run():
        try:
            if count:threads,messages=count_snapshot(archive,*filters)
            else:threads,messages=write_export(archive,Path(folder.name)/'mail.xlsx',*filters)
            with _lock:job.update(status='ready',threads=threads,messages=messages)
        except Exception:
            if folder:folder.cleanup()
            with _lock:job.update(status='failed')
        finally:
            timer=threading.Timer(_ttl,expire,args=(key,));timer.daemon=True;timer.start()
    _workers.submit(run)
    return key


def status(key,owner,mailbox,*,download=False):
    with _lock:
        job=_jobs.get(key)
        if not job or owner!=job['owner'] or mailbox!=job['mailbox']:
            raise HTTPException(404,detail='导出任务不存在或已过期。')
        state=job['status']
        if not download:
            result={'id':key,'status':state}
            if state=='failed':result['detail']='服务器生成失败，请重试。'
            if state=='ready':
                result.update(messages=job['messages'],threads=job['threads'])
                if not job['count']:result['download_url']=f'/review/mailbox/export-jobs/{key}/download'
            return JSONResponse(result,status_code=202 if state=='preparing' else 200,headers={'Cache-Control':'no-store'})
        if state!='ready' or job['count']:raise HTTPException(409,detail='导出文件尚不可下载。')
        file=(Path(job['folder'].name)/'mail.xlsx').open('rb')
        headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="ikarao-'+job['mode']+'.xlsx"',
                 'X-Export-Messages':str(job['messages']),'X-Export-Threads':str(job['threads'])}
    async def chunks():
        import asyncio
        try:
            while block:=await asyncio.to_thread(file.read,256*1024):yield block
        finally:file.close()
    return StreamingResponse(chunks(),headers=headers,media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
