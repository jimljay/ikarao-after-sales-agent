"""On-demand private attachment reads; no background binary prefetch or disk cache."""
from __future__ import annotations
import base64
import hashlib
import json
import os
import tempfile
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
        data=cache.with_suffix('.bin')
        if data.stat().st_size>MAX_BYTES:
            return None
        meta=json.loads(cache.with_suffix('.json').read_text())
        return {'filename':meta['filename'],'mime_type':meta['mime_type'],'data':data.read_bytes()}
    except (OSError,ValueError,KeyError,TypeError):
        return None


def read_attachment(client, thread_id: str, message_id: str, index: int):
    cache=None
    if os.getenv('MAIL_ATTACHMENT_CACHE_DIR'):
        folder=Path(os.environ['MAIL_ATTACHMENT_CACHE_DIR']);folder.mkdir(parents=True,exist_ok=True);folder.chmod(0o700)
        key=hashlib.sha256((client.support_email+'\0'+thread_id+'\0'+message_id+'\0'+str(index)).encode()).hexdigest()
        cache=folder/key
        cached=cached_attachment(client.support_email,thread_id,message_id,index)
        if cached is not None:return cached
    message = client.service.users().messages().get(userId='me', id=message_id, format='full').execute()
    if message.get('threadId') != thread_id:
        raise AttachmentError('附件不属于当前邮件对话。')
    parts = file_parts(message.get('payload') or {})
    if index < 0 or index >= len(parts):
        raise AttachmentError('附件已不存在，请刷新邮件。')
    part = parts[index]
    body = part.get('body') or {}
    if body.get('size', 0) > MAX_BYTES:
        raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。', 413)
    if body.get('attachmentId'):
        body = client.service.users().messages().attachments().get(userId='me', messageId=message_id,
                    id=body['attachmentId']).execute()
    encoded = body.get('data', '')
    if body.get('size', 0) > MAX_BYTES or len(encoded) > (MAX_BYTES + 2) // 3 * 4:
        raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。', 413)
    try:
        content = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
    except (ValueError, TypeError):
        raise AttachmentError('附件数据无法读取，请在 Gmail 中核查。', 502) from None
    if len(content) > MAX_BYTES:
        raise AttachmentError('附件超过 20 MB，请在 Gmail 中下载。', 413)
    meta={'filename':part['filename'],'mime_type':part.get('mimeType','')}
    if cache:
        for suffix,value in [('.bin',content),('.json',json.dumps(meta).encode())]:
            with tempfile.NamedTemporaryFile(dir=folder,delete=False) as out:
                temporary=Path(out.name)
                try:
                    out.write(value)
                    out.flush()
                    temporary.replace(cache.with_suffix(suffix))
                finally:
                    temporary.unlink(missing_ok=True)
    return {'data':content,**meta}
