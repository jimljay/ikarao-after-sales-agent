"""Private, bounded playback reads for immutable incoming mail attachments."""
import asyncio
import hashlib
import re
import time
from collections import OrderedDict

from fastapi import HTTPException
from starlette.responses import Response, StreamingResponse

TYPES = {'video/mp4', 'video/webm', 'video/quicktime'}
BLOCK = 512 * 1024
MAX_RESIDENT = 40 * 1024 * 1024
_cache = OrderedDict()
_loading = {}


async def _fetch(key, reader):
    value = await reader()
    if value['mime_type'] not in TYPES:
        raise HTTPException(415, detail='此附件无法作为视频播放。')
    data = value['data']
    if not data:
        raise HTTPException(422, detail='视频文件为空。')
    result = (data, value['mime_type'], '"' + hashlib.sha256(data).hexdigest() + '"')
    while _cache and sum(len(item[1][0]) for item in _cache.values()) + len(data) > MAX_RESIDENT:
        _cache.popitem(last=False)
    if len(data) <= MAX_RESIDENT:
        _cache[key] = (time.monotonic() + 120, result)
    return result


async def source(key, reader):
    now = time.monotonic()
    for expired in [k for k, (until, _) in _cache.items() if until <= now]:
        del _cache[expired]
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key][1]
    task = _loading.get(key)
    if task is None:
        task = asyncio.create_task(_fetch(key, reader))
        _loading[key] = task
        def finished(done):
            _loading.pop(key, None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
    return await asyncio.shield(task)


def media_response(data, mime, etag, request):
    headers = {'Cache-Control': 'private, no-cache', 'Vary': 'Cookie, Authorization',
               'ETag': etag, 'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff',
               'Content-Security-Policy': "default-src 'none'; sandbox"}
    size = len(data)
    def body(start, end, status):
        length = end-start+1
        headers['Content-Length'] = str(length)
        view = memoryview(data)
        if length <= BLOCK:
            return Response(view[start:end+1], status_code=status, media_type=mime, headers=headers)
        async def chunks():
            for offset in range(start, end+1, 64*1024):
                yield view[offset:min(offset+64*1024, end+1)]
                await asyncio.sleep(0)
        return StreamingResponse(chunks(), status_code=status, media_type=mime, headers=headers)
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)
    requested = request.headers.get('range')
    if not requested or request.headers.get('if-range', etag) != etag:
        return body(0, size-1, 200)
    match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', requested.strip(), re.I)
    if match and any(match.groups()):
        first, last = match.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(size-1, int(last)) if first and last else size-1
        if first and not last:
            end = min(end, start + BLOCK - 1)
        if 0 <= start <= end:
            headers['Content-Range'] = f'bytes {start}-{end}/{size}'
            return body(start, end, 206)
    return Response(status_code=416, headers={**headers, 'Content-Range': f'bytes */{size}'})
