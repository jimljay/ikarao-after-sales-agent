"""Server-side Zoom Phone media access. Only a workbench-authorized record may call this module."""
from concurrent.futures import Future
from contextlib import contextmanager, suppress
import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
import weakref
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

SCOPE = {'phone:read:call_recording:admin'}
OAUTH_DEADLINE = 15.0
TRANSCRIPT_DEADLINE = 30.0
AUDIO_SETUP_DEADLINE = 20.0
AUDIO_STREAM_DEADLINE = 300.0
AUDIO_MAX_BYTES = 100 * 1024 * 1024
AUDIO_MAX_CONCURRENT = 8
MEDIA_MAX_WORKERS = 16
_audio_slots = threading.BoundedSemaphore(AUDIO_MAX_CONCURRENT)
_media_workers = threading.BoundedSemaphore(MEDIA_MAX_WORKERS)
_token_lock = threading.Lock()
_cached = None
_MEDIA_ID = re.compile(r'[A-Za-z0-9._~-]{1,512}')


def media_id(url, kind):
    if not isinstance(url, str):
        return None
    path = urlsplit(url)
    prefix = {'audio':'recording','transcript':'recording_transcript'}[kind]
    marker = '/' + prefix + '/download/'
    if path.scheme != 'https' or not zoom_host(path.hostname) or marker not in path.path:
        return None
    value = path.path.rsplit(marker, 1)[1]
    return value if _MEDIA_ID.fullmatch(value) and value not in ('.', '..') else None


def zoom_host(host):
    return bool(host and (host == 'zoom.us' or host.endswith('.zoom.us') or host == 'zoom.com' or host.endswith('.zoom.com')))


@contextmanager
def _deadline_timer(deadline, close):
    # Socket timeouts reset on progress. Interrupt even a continuously trickling peer.
    if deadline is None:
        yield
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HTTPException(504, detail='Zoom 媒体读取超时。')
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        close()

    timer = threading.Timer(max(0.001, remaining), on_timeout)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        # Do not let a racing callback close the next request on this transport.
        timer.join()
        if timed_out.is_set():
            raise HTTPException(504, detail='Zoom 媒体读取超时。') from None
        _check_deadline(deadline)


def _wait_for_call(remaining, fn, abort, late_close, *, timeout_error):
    """Bound blocking opens even when closing the transport cannot interrupt DNS."""
    if remaining <= 0:
        raise timeout_error
    deadline = time.monotonic() + remaining
    done = threading.Event()
    lock = threading.Lock()
    abandoned = False
    outcome = None

    def discard(value):
        if value is not None and value[1] is None and late_close is not None:
            with suppress(Exception):
                late_close(value[0])
        with suppress(Exception):
            abort()

    def worker():
        nonlocal outcome
        try:
            value = (fn(), None)
        except BaseException as exc:
            value = (None, exc)
        with lock:
            if not abandoned:
                outcome = value
                done.set()
                return
        discard(value)

    # A timed-out caller can leave a blocked transport running in the background.
    workers = _media_workers

    def runner():
        try:
            worker()
        finally:
            workers.release()

    if not workers.acquire(blocking=False):
        raise HTTPException(503, detail='Zoom 媒体读取繁忙，请稍后重试。')
    try:
        threading.Thread(target=runner, daemon=True).start()
    except BaseException:
        workers.release()
        raise
    remaining = deadline - time.monotonic()
    if done.wait(timeout=max(0.001, remaining)) and time.monotonic() < deadline:
        result, error = outcome
        if error is not None:
            raise error
        return result

    # The worker may have published between wait() expiring and acquiring the lock.
    with lock:
        abandoned = True
        pending = outcome
    discard(pending)
    raise timeout_error


def _call_with_deadline(deadline, fn, abort, late_close=None):
    if deadline is None:
        return fn()
    return _wait_for_call(deadline - time.monotonic(), fn, abort, late_close,
                          timeout_error=HTTPException(504, detail='Zoom 媒体读取超时。'))


def request(transport, method, url, headers, body=b'', *, deadline=None, on_timeout=None):
    # Low-level transport avoids HTTP client logs of signed media URLs.
    remaining = 12.0
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HTTPException(504, detail='Zoom 媒体读取超时。')
    timeout = httpx.Timeout(min(12.0, remaining), connect=min(5.0, remaining),
                            write=min(12.0, remaining), pool=remaining)
    req = httpx.Request(method, url, headers=headers, content=body,
                        extensions={'timeout': timeout.as_dict()})

    def late_close(response):
        try:
            response.close()
        finally:
            # get_media's cleanup is one-shot. A late connection needs another close.
            if on_timeout is not None:
                transport.close()

    return _call_with_deadline(deadline, lambda: transport.handle_request(req),
                               on_timeout or transport.close, late_close)


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise HTTPException(504, detail='Zoom 媒体读取超时。')


def _reject_encoded(response):
    for token in response.headers.get('content-encoding', '').split(','):
        if token.strip().lower() not in ('', 'identity'):
            raise HTTPException(502, detail='Zoom 返回了不支持的内容编码。')


def limited(response, maximum, *, deadline=None, on_timeout=None):
    _reject_encoded(response)
    body = bytearray()
    with _deadline_timer(deadline, on_timeout or response.close):
        for piece in response.iter_raw():
            _check_deadline(deadline)
            if len(body) + len(piece) > maximum:
                raise HTTPException(502, detail='Zoom 返回的内容超过了读取上限。')
            body.extend(piece)
    return body


def token(transport, *, deadline=None):
    global _cached
    auth_deadline = time.monotonic() + OAUTH_DEADLINE
    if deadline is not None:
        auth_deadline = min(deadline, auth_deadline)
    try:
        client_id = os.environ['ZOOM_PHONE_CLIENT_ID'].strip()
        account_id = os.environ['ZOOM_PHONE_ACCOUNT_ID'].strip()
        secret = Path(os.environ['ZOOM_PHONE_CLIENT_SECRET_FILE']).read_text().strip()
    except (KeyError, OSError, UnicodeError):
        raise HTTPException(503, detail='Zoom 服务授权尚未配置。') from None
    if not all((client_id,account_id,secret)):
        raise HTTPException(503,detail='Zoom 服务授权尚未配置。')
    identity = hashlib.sha256(json.dumps([account_id,client_id,secret]).encode()).digest()
    wait = max(0.0, auth_deadline - time.monotonic())
    if not _token_lock.acquire(timeout=wait):
        raise HTTPException(504, detail='Zoom 媒体读取超时。')
    try:
        _check_deadline(auth_deadline)
        if _cached and _cached[0]==identity and _cached[1]>time.monotonic():
            return _cached[2]
        auth=base64.b64encode((client_id+':'+secret).encode()).decode()
        form=urlencode({'grant_type':'account_credentials','account_id':account_id}).encode()
        response=request(transport,'POST','https://zoom.us/oauth/token',
                         {'Authorization':'Basic '+auth,'Content-Type':'application/x-www-form-urlencoded',
                          'Accept-Encoding':'identity'},form,
                         deadline=auth_deadline)
        try:
            if response.status_code != 200:
                raise HTTPException(503,detail='Zoom 服务授权未生效。')
            data=json.loads(limited(response, 65536, deadline=auth_deadline))
            if not isinstance(data,dict) or not isinstance(data.get('access_token'),str) or not data['access_token']:
                raise HTTPException(502,detail='Zoom 授权响应无效。')
            lifetime=data.get('expires_in')
            if type(lifetime) is not int or lifetime<=0:
                raise HTTPException(502,detail='Zoom 授权响应无效。')
            if not isinstance(data.get('scope'),str) or not SCOPE.issubset(data['scope'].split()):
                raise HTTPException(403,detail='Zoom 应用缺少电话录音读取权限。')
            _cached=(identity,time.monotonic()+min(3600,lifetime)-60,data['access_token'])
            return _cached[2]
        finally:
            response.close()
    finally:
        _token_lock.release()


_inflight_text = {}
_text_lock = threading.Lock()


def member_transcript(file_id, byte_range, access):
    """Share overlapping reads by this member; the next open checks Zoom again."""
    key = (hashlib.sha256(access.encode()).digest(), file_id, byte_range)
    with _text_lock:
        pending = _inflight_text.get(key)
        if pending is None:
            if len(_inflight_text) >= 4:
                raise HTTPException(503, '转写读取繁忙，请稍后重试。')
            future = _inflight_text[key] = Future()
    if pending is not None:
        try:
            return pending.result(timeout=45)
        except TimeoutError:
            raise HTTPException(503, '转写读取暂时超时。') from None
    try:
        result = get_media({'transcript_file':file_id}, 'transcript', byte_range, member_token=access)
        future.set_result(result)
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _text_lock:
            del _inflight_text[key]


class _GuardedAudioResponse(StreamingResponse):
    def __init__(self, content, *, cleanup, deadline=None, **kwargs):
        super().__init__(content, background=BackgroundTask(cleanup), **kwargs)
        self._cleanup = cleanup
        self._stream_deadline = deadline if deadline is not None else time.monotonic() + AUDIO_STREAM_DEADLINE
        self._finalizer = weakref.finalize(self, cleanup)

    async def __call__(self, scope, receive, send):
        try:
            # Time spent queued before ASGI dispatch also counts against the stream budget.
            remaining = self._stream_deadline - time.monotonic()
            if remaining <= 0:
                raise HTTPException(504, detail='Zoom 媒体读取超时。')
            await asyncio.wait_for(super().__call__(scope, receive, send), timeout=remaining)
        except TimeoutError:
            # The response may have already started. End it without sending another status.
            pass
        finally:
            self._cleanup()
            self._finalizer.detach()


def get_media(record, kind, byte_range=None, *, member_token=None):
    file_id = record.get(kind+'_file')
    if not file_id:
        raise HTTPException(404,detail='Zoom 尚未提供可读的媒体文件。')
    if member_token is None and (kind != 'audio' or record.get('restricted')
                                 or record.get('confirmed_audio_file') != file_id):
        raise HTTPException(403, detail='缺少本项媒体的本人访问许可。')
    folder='recording' if kind=='audio' else 'recording_transcript'
    path='https://api.zoom.us/v2/phone/'+folder+'/download/'+file_id
    slot_acquired = False
    if kind == 'audio':
        slot_acquired = _audio_slots.acquire(blocking=False)
        if not slot_acquired:
            raise HTTPException(503, detail='录音读取繁忙，请稍后重试。')
    transport = None
    response=None
    closed=False
    close_lock = threading.Lock()
    stream_timer = None

    def close():
        nonlocal closed
        with close_lock:
            if closed:
                return
            closed = True
            if stream_timer is not None:
                stream_timer.cancel()
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    if transport is not None:
                        transport.close()
                finally:
                    if slot_acquired:
                        _audio_slots.release()

    try:
        deadline = time.monotonic() + (AUDIO_SETUP_DEADLINE if kind == 'audio' else TRANSCRIPT_DEADLINE)
        transport = httpx.HTTPTransport(trust_env=False, retries=0)
        headers={'Authorization':'Bearer '+(token(transport, deadline=deadline) if member_token is None else member_token), 'Accept-Encoding':'identity'}
        if byte_range and re.fullmatch(r'bytes=\d{0,15}-\d{0,15}',byte_range) and byte_range!='bytes=-':
            headers['Range']=byte_range
        response=request(transport,'GET',path,headers,deadline=deadline,on_timeout=close)
        for _ in range(3):
            if response.status_code not in (301,302,303,307,308):
                break
            url=urlsplit(urljoin(path,response.headers.get('location','')))
            if (url.scheme!='https' or not zoom_host(url.hostname) or url.username or url.password
                    or url.port not in (443,None) or url.fragment):
                raise HTTPException(502,detail='Zoom 文件跳转地址未获允许。')
            response.close()
            path=url.geturl()
            # A signed destination gets its own URL only, never the app bearer.
            headers.pop('Authorization',None)
            response=request(transport,'GET',path,headers,deadline=deadline,on_timeout=close)
        _check_deadline(deadline)
        if response.status_code not in (200,206):
            status=response.status_code if response.status_code in (403,404,416,429) else 502
            if member_token and response.status_code==401:status=401
            if member_token:
                label='文字稿' if kind=='transcript' else '录音'
                message={401:'本人授权需要重新验证',403:'本人访问受限',404:'尚未提供',429:'读取受限流影响'}.get(status,'暂时无法读取')
                raise HTTPException(status,detail=label+message+'。')
            raise HTTPException(status,detail='Zoom 暂未提供可访问的录音或文字稿。')
        if kind=='transcript':
            try:
                data=json.loads(limited(response, 4 * 1024 * 1024, deadline=deadline, on_timeout=close))
            finally:
                close()
            text, cues = transcript_lines(data)
            return {'text':text,'cues':cues,'recognition_text':transcript_text(data,mark_staff=True)}
        _reject_encoded(response)
        mime=response.headers.get('content-type','').split(';')[0].lower()
        if not (mime.startswith('audio/') or mime in ('application/octet-stream','video/mp4')):
            raise HTTPException(502,detail='Zoom 返回了无法播放的文件类型。')
        safe={k:response.headers[k] for k in ('content-length','content-range','accept-ranges') if k in response.headers}
        length = safe.get('content-length')
        if length is not None:
            if not (length.isascii() and length.isdecimal()):
                del safe['content-length']
            else:
                # Compare decimal strings to handle arbitrarily long headers without int conversion.
                digits = length.lstrip('0') or '0'
                limit = str(AUDIO_MAX_BYTES)
                if (len(digits), digits) > (len(limit), limit):
                    raise HTTPException(502, detail='Zoom 返回的内容超过了读取上限。')
        safe.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        stream_deadline = time.monotonic() + AUDIO_STREAM_DEADLINE

        def chunks():
            try:
                total = 0
                for piece in response.iter_raw():
                    if time.monotonic() >= stream_deadline or total + len(piece) > AUDIO_MAX_BYTES:
                        raise RuntimeError('Zoom audio stream limit exceeded')
                    total += len(piece)
                    yield piece
                    if time.monotonic() >= stream_deadline:
                        raise RuntimeError('Zoom audio stream limit exceeded')
            finally:
                close()
        result = _GuardedAudioResponse(chunks(), status_code=response.status_code, headers=safe,
                                       media_type=mime, cleanup=close, deadline=stream_deadline)
        # The timer and finalizer must only retain cleanup, never the ASGI response.
        stream_timer = threading.Timer(max(0.0, stream_deadline - time.monotonic()), close)
        stream_timer.daemon = True
        stream_timer.start()
        return result
    except httpx.TimeoutException:
        close()
        raise HTTPException(504, detail='Zoom 媒体读取超时。') from None
    except (httpx.HTTPError,ValueError,UnicodeError):
        close()
        raise HTTPException(502,detail='Zoom 媒体读取失败。') from None
    except BaseException:
        close()
        raise


def transcript_text(data, *, mark_staff=False):
    return transcript_lines(data, mark_staff=mark_staff)[0]


def transcript_lines(data, *, mark_staff=False):
    lines=[]
    cues={}

    def start_seconds(value):
        for field, factor in (('start_time_ms', .001), ('start_ms', .001), ('start_seconds', 1)):
            offset = value.get(field)
            if type(offset) in (int, float) and 0 <= offset <= 172800 / factor:
                return offset * factor
        offset = value.get('start_time')
        if isinstance(offset, str) and re.fullmatch(r'(?:[0-9]{1,2}:)?[0-5]?[0-9]:[0-5][0-9](?:[.,][0-9]{1,3})?', offset):
            return sum(float(part.replace(',', '.')) * 60**i
                       for i, part in enumerate(reversed(offset.split(':'))))
        return None
    def visit(value, staff=False):
        if isinstance(value,list):
            for item in value:
                visit(item,staff)
        elif isinstance(value,dict):
            role=value.get('speaker_type') or value.get('role') or value.get('speaker')
            staff=staff or (isinstance(role,str) and role.casefold() in ('agent','support','callee','representative','operator'))
            for key in ('text','transcript','transcript_text','transcription','sentence','content'):
                if isinstance(value.get(key),str) and value[key].strip():
                    line=value[key].strip()
                    offset = start_seconds(value)
                    if offset is not None:
                        cues[str(len(lines)+1)] = offset
                    if staff and mark_staff:
                        lines.extend('Agent: '+part for part in line.splitlines())
                    else:
                        lines.extend(line.split('\n'))
                    return
            for key in ('transcript','transcripts','transcription','segments','lines','result','data','recording_transcript','content','timeline'):
                if isinstance(value.get(key),(dict,list)):
                    visit(value[key],staff)
                    return
    visit(data)
    if not lines:
        raise HTTPException(502,detail='Zoom 返回了尚不能解析的文字稿格式。')
    return '\n'.join(lines), cues
