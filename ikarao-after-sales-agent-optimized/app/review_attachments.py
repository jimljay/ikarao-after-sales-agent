"""On-demand private attachment reads; no background binary prefetch of file bodies."""
from __future__ import annotations
import base64
import hashlib
import json
import sqlite3
import zlib
from contextlib import closing, contextmanager
import os
from app import storage_budget
from pathlib import Path

MAX_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif'}

class AttachmentError(ValueError):
    def __init__(self, message: str, status_code: int = 404):
        super().__init__(message)
        self.status_code = status_code


def file_parts(payload):
    # Preserve existing attachment indexes, including disk-cache keys. Append
    # unnamed embedded customer photos after every previously named part.
    named,inline=[],[]
    def collect(part):
        mime=part.get('mimeType','').lower()
        body=part.get('body') or {}
        if part.get('filename'):
            named.append(part)
        elif mime in IMAGE_TYPES|{'image/bmp','image/tiff','image/heic'} and (body.get('attachmentId') or body.get('data')):
            inline.append({**part,'filename':f"inline-{len(inline)+1}.{mime.split('/')[-1]}"})
        for child in part.get('parts') or []:
            collect(child)
    collect(payload)
    return named+inline


def cached_attachment(mailbox, thread_id, message_id, index):
    """Local bytes only. A cache miss must never initiate a Gmail request."""
    directory=os.getenv('MAIL_ATTACHMENT_CACHE_DIR')
    if not directory:
        return None
    key=hashlib.sha256((mailbox+'\0'+thread_id+'\0'+message_id+'\0'+str(index)).encode()).hexdigest()
    cache=Path(directory)/key
    try:
        return storage_budget.load(cache, MAX_BYTES)
    except (OSError,ValueError,KeyError,TypeError):
        return None


def mirrored_thread(mailbox, thread_id, revision=None):
    """Bounded read of this mailbox's complete Gmail snapshot."""
    from app import mail_sync
    if not isinstance(mailbox,str) or not mailbox or not thread_id:
        return None
    path=Path(mail_sync.archive_path())
    if not path.is_file():return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            row=db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=?',
                           (mailbox.lower(),thread_id)).fetchone()
        if row:
            decoder=zlib.decompressobj()
            raw=decoder.decompress(row[0],64*1024*1024)
            if not decoder.eof:return None
            thread=json.loads(raw)
            if thread.get('id')!=thread_id:return None
            if revision is not None and str(thread.get('historyId',''))!=str(revision):return None
            if thread.get('messages') and all(m.get('threadId',thread_id)==thread_id for m in thread['messages']):
                return thread
    except (sqlite3.Error,zlib.error,ValueError,TypeError,AttributeError,RecursionError):
        return None


def mirrored_parts(mailbox, thread_id, message_id):
    thread=mirrored_thread(mailbox,thread_id)
    if thread and message_id:
        for message in thread['messages']:
            if message.get('id')==message_id:
                return file_parts(message.get('payload') or {})
    return []


def local_attachment(mailbox, thread_id, message_id, index):
    value=cached_attachment(mailbox,thread_id,message_id,index)
    if value and value.get('data'):return value
    parts=mirrored_parts(mailbox,thread_id,message_id)
    if 0<=index<len(parts):
        part=parts[index]
        body=part.get('body') or {}
        if body.get('data'):
            try:return decode_body(part,body)
            except AttachmentError as exc:
                if exc.status_code!=502:raise
    return None


@contextmanager
def attachment_lock(cache):
    """One fill per bounded lock stripe across the interactive and OCR processes."""
    if cache is None or os.name!='posix':
        yield
        return
    import fcntl
    try:
        cache.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        lock=(cache.parent/('.fetch-'+cache.name[:2])).open('a+b')
    except OSError:
        yield
        return
    with lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield


def read_attachment(client, thread_id: str, message_id: str, index: int):
    if index<0:raise AttachmentError('无效的附件序号。')
    mailbox=client.support_email
    cache=None
    if os.getenv('MAIL_ATTACHMENT_CACHE_DIR'):
        key=hashlib.sha256(('\0'.join([mailbox,thread_id,message_id,str(index)])).encode()).hexdigest()
        cache=Path(os.environ['MAIL_ATTACHMENT_CACHE_DIR'])/key
    with attachment_lock(cache):
        if cache:
            value=cached_attachment(mailbox,thread_id,message_id,index)
            if value and value.get('data'):return value
        parts=mirrored_parts(mailbox,thread_id,message_id)
        part=parts[index] if index<len(parts) else {}
        body=part.get('body') or {}
        if body.get('data'):
            try:return decode_body(part,body)
            except AttachmentError as exc:
                if exc.status_code!=502:raise
        if not body.get('attachmentId'):
            message=client.service.users().messages().get(userId='me',id=message_id,format='full').execute()
            if message.get('threadId')!=thread_id or message.get('id',message_id)!=message_id:
                raise AttachmentError('附件不属于当前邮件对话。')
            parts=file_parts(message.get('payload') or {})
            if index>=len(parts):raise AttachmentError('附件已不存在，请刷新邮件。')
            part=parts[index]
            body=part.get('body') or {}
        if body.get('size',0)>MAX_BYTES:
            raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。',413)
        if body.get('attachmentId'):
            body=client.service.users().messages().attachments().get(
                userId='me',messageId=message_id,id=body['attachmentId']).execute()
        value=decode_body(part,body)
        if cache:
            try:
                storage_budget.save(cache,value['data'],{k:value[k] for k in ('filename','mime_type')})
            except OSError:
                pass
        return value


def decode_body(part,body):
    encoded=body.get('data','')
    if not encoded and (body.get('size') or (part.get('body') or {}).get('size')):
        raise AttachmentError('附件内容不完整，请重试。',502)
    if body.get('size', 0) > MAX_BYTES or len(encoded) > (MAX_BYTES + 2) // 3 * 4:
        raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。', 413)
    try:
        content = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
    except (ValueError, TypeError):
        raise AttachmentError('附件数据无法读取，请在 Gmail 中核查。', 502) from None
    if len(content) > MAX_BYTES:
        raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。', 413)
    meta={'filename':part['filename'],'mime_type':part.get('mimeType','')}
    return {'data':content,**meta}
