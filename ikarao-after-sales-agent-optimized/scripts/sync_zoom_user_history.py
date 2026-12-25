"""Run in a single-writer timer with a provisioned user-grant directory."""
import base64
from contextlib import ExitStack, suppress
import fcntl
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.zoom_user_history import SCOPE, key, reconcile
from app.zoom_phone import channel_target

OAUTH_MAX_BYTES = 64 * 1024
HISTORY_PAGE_MAX_BYTES = 2 * 1024 * 1024
REQUEST_DEADLINE = 20.0


def _close_transport(client):
    with suppress(Exception):
        transport = getattr(client, '_transport', None)
        if transport is not None:
            transport.close()


def _open_stream(client, method, url, kwargs, deadline):
    """Bound stream entry even when transport.close() cannot interrupt DNS."""
    done = threading.Event()
    lock = threading.Lock()
    abandoned = False
    outcome = None

    def discard(result):
        if result is not None and not isinstance(result, BaseException):
            with suppress(Exception):
                result[0].__exit__(None, None, None)
        _close_transport(client)

    def worker():
        nonlocal outcome
        try:
            cm = client.stream(method, url, **kwargs)
            result = (cm, cm.__enter__())
        except BaseException as exc:
            result = exc
        with lock:
            if not abandoned:
                outcome = result
                done.set()
                return
        discard(result)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Zoom response deadline exceeded')
    if 'timeout' not in kwargs:
        kwargs['timeout'] = httpx.Timeout(min(15.0, remaining), pool=remaining)
    threading.Thread(target=worker, daemon=True).start()
    remaining = deadline - time.monotonic()
    if remaining > 0 and done.wait(remaining) and time.monotonic() < deadline:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    # Take ownership of any result published between wait expiry and the lock.
    with lock:
        abandoned = True
        pending = outcome
    discard(pending)
    raise TimeoutError('Zoom response deadline exceeded')


def _read_json_stream(client, method, url, *, maximum, deadline_seconds=REQUEST_DEADLINE,
                      on_status=None, **kwargs):
    headers = httpx.Headers(kwargs.get('headers'))
    headers['Accept-Encoding'] = 'identity'
    kwargs['headers'] = headers
    deadline = time.monotonic() + deadline_seconds
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        with suppress(Exception):
            response.close()
        _close_transport(client)

    def check_deadline():
        if timed_out.is_set() or time.monotonic() >= deadline:
            raise TimeoutError('Zoom response deadline exceeded')

    body = bytearray()
    timer = None
    try:
        with ExitStack() as stack:
            cm, response = _open_stream(client, method, url, kwargs, deadline)
            stack.push(cm)
            timer = threading.Timer(deadline - time.monotonic(), on_timeout)
            timer.daemon = True
            timer.start()
            check_deadline()
            if on_status:
                on_status(response.status_code)
            response.raise_for_status()
            encodings = response.headers.get('Content-Encoding', '').split(',')
            if any(token.strip().lower() not in ('', 'identity') for token in encodings):
                raise ValueError('unexpected content encoding')
            for piece in response.iter_raw():
                check_deadline()
                if len(body) + len(piece) > maximum:
                    raise ValueError('Zoom response too large')
                body.extend(piece)
        check_deadline()
    except Exception as exc:
        if timed_out.is_set():
            raise TimeoutError('Zoom response deadline exceeded') from exc
        raise
    finally:
        if timer is not None:
            timer.cancel()
    return json.loads(body.decode('utf-8'))


def write_private(path, data):
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as f:
        json.dump(data,f);f.flush();os.fsync(f.fileno())
    os.replace(f.name,path)

def run(client, store, target, path, now):
    if target is None or os.getenv('ZOOM_PHONE_EXTENSION')!='802':
        raise ValueError('incorrect target')
    grant=json.loads(path.read_text())
    if grant.get('owner')!=target[2] or grant.get('scope')!=SCOPE:
        raise ValueError('incorrect grant')
    def invalidate():
        store._atomic(key(target),lambda old:(dict(kind='zoom802_history',synced_at=now,rows=[]),None))
    if now+60>=grant.get('expires',0) or not grant.get('access_token'):
        form={'grant_type':'refresh_token','refresh_token':grant['refresh_token']}
        auth=None
        if grant.get('confidential'):
            auth=(grant['client_id'],path.with_name('oauth-client-secret').read_text().strip())
        else:
            form['client_id']=grant['client_id']
        def oauth_status(status):
            if status in (400, 401, 403):
                invalidate()

        updated = _read_json_stream(
            client, 'POST', 'https://zoom.us/oauth/token', maximum=OAUTH_MAX_BYTES,
            data=form, auth=auth, on_status=oauth_status)
        # The access token came directly from Zoom. Fail closed if the subject
        # cannot be confirmed from this token representation.
        part=updated['access_token'].split('.')[1]
        claims=json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
        if not hmac.compare_digest(claims.get('uid',''),target[2]) or set(updated.get('scope','').split())!={SCOPE}:
            invalidate();raise ValueError('grant identity changed')
        grant.update(access_token=updated['access_token'],refresh_token=updated['refresh_token'],expires=now+int(updated['expires_in']))
        write_private(path,grant)
    def history_status(status):
        if status in (401, 403):
            invalidate()
            grant.pop('access_token', None)
            write_private(path, grant)

    def fetch(url, params):
        return _read_json_stream(
            client, 'GET', url, maximum=HISTORY_PAGE_MAX_BYTES, params=params,
            headers={'Authorization': 'Bearer ' + grant['access_token']}, on_status=history_status)
    return reconcile(fetch,store,target,now)

def read_once(client, store, target, access, expected_owner, now):
    if not target or os.getenv('ZOOM_PHONE_EXTENSION') != '802' or target[2] != expected_owner:
        raise ValueError('incorrect target')
    def invalidate():
        store._atomic(key(target), lambda old: (dict(kind='zoom802_history', synced_at=now, rows=[]), None))
    if not access:
        invalidate()
        return 0
    def history_status(status):
        if status in (401, 403):
            invalidate()

    def fetch(url, params):
        return _read_json_stream(
            client, 'GET', url, maximum=HISTORY_PAGE_MAX_BYTES, params=params,
            headers={'Authorization': 'Bearer ' + access}, on_status=history_status)
    return reconcile(fetch, store, target, now)

if __name__=='__main__':
    from app.main import base_operations
    os.umask(0o077)
    if sys.argv[1:] == ['--once-stdin']:
        request = json.load(sys.stdin)
        try:
            with httpx.Client(timeout=15,trust_env=False,follow_redirects=False) as client:
                target=channel_target()
                from app.zoom_personal_media import set_session, session, review_details
                try:
                    added=read_once(client,base_operations(),target,request['access'],request['owner'],time.time())
                except Exception:
                    set_session(target,'','',0,time.time())
                    raise
                now=time.time()
                set_session(target,request['access'],request.get('scope',''),request.get('expires',0),now)
                grant=session(target,now) if target else None
                if grant:
                    review_details(client,base_operations(),target,grant,now)
            print('802 history additions:', added)
        except httpx.HTTPStatusError as exc:
            sys.exit(77 if exc.response.status_code in (401,403) else 1)
        sys.exit(0)
    grant_path=Path(os.environ['ZOOM_802_USER_GRANT_FILE'])
    if grant_path.exists():
        try:
            with grant_path.with_suffix('.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with httpx.Client(timeout=15,trust_env=False,follow_redirects=False) as client:
                    added=run(client,base_operations(),channel_target(),grant_path,time.time())
            print('802 call history reconciled; new:',added)
        except BlockingIOError:
            pass
        except Exception as exc:
            print('802 call history sync failed:',type(exc).__name__);sys.exit(1)
