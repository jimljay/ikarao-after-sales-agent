"""Bounded, private export work for the single-process shared-mailbox workbench."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import tempfile
import threading
import time
import uuid

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from app.mail_export import (ALL_MESSAGES, EXPORT_MEDIA, STALE_SELECTION, matching_groups, selected_rows, snapshot_version,
                             thread_rows, write_export)

_workers=ThreadPoolExecutor(max_workers=2,thread_name_prefix='mail-export')
_lock=threading.Lock()
_jobs={}
_ttl=1200


def count_snapshot(archive, state, q, scope, mode, selection=ALL_MESSAGES, snapshot=None):
    messages = threads = 0
    previous = None
    with archive.connection() as db:
        db.execute('BEGIN')
        snapshot_version(archive, db, state, q, scope, snapshot)
        for tid, _, ids in matching_groups(archive, db, state, q, scope, mode, selection):
            messages += len(ids)
            if tid != previous:
                previous = tid
                threads += 1
    return threads, messages


def message_page(archive, state, q, scope, mode, offset, limit, snapshot):
    result = []
    skipped = 0
    with archive.connection() as db:
        db.execute('BEGIN')
        version = snapshot_version(archive, db, state, q, scope, snapshot)
        for tid, marked, ids in matching_groups(archive, db, state, q, scope, mode, ALL_MESSAGES):
            if skipped + len(ids) <= offset:
                skipped += len(ids)
                continue
            wanted = ids[max(0, offset-skipped):][:limit+1-len(result)]
            rows = selected_rows(thread_rows(archive, db, tid), marked, mode, tid)
            by_id = {row[9]: row for row in rows}
            for mid in wanted:
                row = by_id[mid]
                result.append(dict(message_id=mid, thread_id=tid, date=row[0], direction=row[1],
                                   sender=row[2], to=row[3], subject=row[6]))
            if len(result) > limit:
                break
            skipped += len(ids)
    return dict(messages=result[:limit], next_offset=offset+limit if len(result)>limit else None,
                snapshot=version)


def expire(key):
    with _lock:
        job=_jobs.pop(key,None)
    if job and job['folder']:job['folder'].cleanup()


def start(archive,owner,filters,*,count=False,file_format='xlsx'):
    state, q, scope, mode, *options = filters
    selection, expected = options or (ALL_MESSAGES, None)
    filters = (state, q, scope, mode, selection, expected)
    with archive.connection() as db:
        db.execute('BEGIN')
        marker = snapshot_version(archive, db, state, q, scope, expected)
    # A count job can outlive the selection UI. Retain a fingerprint, not up to
    # 100,000 caller-provided IDs in every completed job for its entire TTL.
    members = hashlib.sha256(json.dumps(sorted(selection.ids), separators=(',', ':')).encode()).digest()
    identity = (archive.path, archive.mailbox, owner, count, state, q, scope, mode,
                selection.kind, members, expected, None if count else file_format, marker)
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
             'status':'preparing','count':count,'mode':mode,'format':file_format,'created':time.time()}
        _jobs[key]=job
    def run():
        try:
            if count:threads,messages=count_snapshot(archive,*filters)
            else:threads,messages=write_export(archive,Path(folder.name)/('mail.'+file_format),*filters,file_format=file_format)
            with _lock:job.update(status='ready',threads=threads,messages=messages)
        except HTTPException as exc:
            if folder:folder.cleanup()
            with _lock:job.update(status='failed', stale=exc.status_code==409)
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
            if state=='failed':result['detail']=STALE_SELECTION if job.get('stale') else '服务器生成失败，请重试。'
            if state=='ready':
                result.update(messages=job['messages'],threads=job['threads'])
                if not job['count']:
                    result.update(download_url=f'/review/mailbox/export-jobs/{key}/download', format=job['format'])
            return JSONResponse(result,status_code=202 if state=='preparing' else 200,headers={'Cache-Control':'no-store'})
        if state!='ready' or job['count']:raise HTTPException(409,detail='导出文件尚不可下载。')
        file_format = job['format']
        file=(Path(job['folder'].name)/('mail.'+file_format)).open('rb')
        headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="ikarao-'+job['mode']+'.'+file_format+'"',
                 'X-Export-Messages':str(job['messages']),'X-Export-Threads':str(job['threads'])}
    async def chunks():
        import asyncio
        try:
            while block:=await asyncio.to_thread(file.read,256*1024):yield block
        finally:file.close()
    return StreamingResponse(chunks(),headers=headers,media_type=EXPORT_MEDIA[file_format])
