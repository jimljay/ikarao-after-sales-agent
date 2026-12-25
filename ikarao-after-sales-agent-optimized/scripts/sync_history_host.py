"""Refresh only the selected 802 member grant on the host. Pass access over stdin."""
import base64
from contextlib import suppress
import hmac
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler

DIR = Path('/opt/ikarao-zoom-802/user-history-private')
SCOPE = 'phone:read:list_call_logs'
ALLOWED_SCOPES = {SCOPE, 'phone:read:call_recording', 'phone:read:recording_transcript'}
OAUTH_MAX_BYTES = 64 * 1024
OAUTH_DEADLINE = 20.0


def valid_scopes(scopes):
    values = set(scopes.split()) if isinstance(scopes, str) else set()
    return SCOPE in values and values <= ALLOWED_SCOPES


def _read_limited_json(response, maximum=OAUTH_MAX_BYTES, deadline_seconds=OAUTH_DEADLINE, *,
                       deadline=None):
    if deadline is None:
        deadline = time.monotonic() + deadline_seconds
    timed_out = threading.Event()

    def remaining_time():
        remaining = deadline - time.monotonic()
        if timed_out.is_set() or remaining <= 0:
            raise TimeoutError('OAuth response deadline exceeded')
        return remaining

    def abort():
        timed_out.set()
        with suppress(Exception):
            response.close()

    remaining = remaining_time()
    headers = getattr(response, 'headers', None)
    if headers is not None:
        if hasattr(headers, 'get_all'):
            encodings = headers.get_all('Content-Encoding') or []
        else:
            encodings = [headers.get('Content-Encoding', '')]
        if any(token.strip().lower() not in ('', 'identity')
               for value in encodings for token in value.split(',')):
            raise ValueError('unexpected content encoding')

    read = response.read1 if hasattr(response, 'read1') else response.read
    body = bytearray()
    timer = threading.Timer(max(0.001, remaining), abort)
    timer.daemon = True
    timer.start()
    try:
        while True:
            if getattr(response, 'isclosed', lambda: False)() is True:
                break
            raw = getattr(getattr(response, 'fp', None), 'raw', None)
            sock = getattr(raw, '_sock', None)
            try:
                if sock is not None and getattr(sock, 'fileno', lambda: 0)() != -1:
                    sock.settimeout(max(0.05, remaining))
            except OSError:
                if timed_out.is_set() or not getattr(response, 'isclosed', lambda: False)():
                    raise
                break
            piece = read(min(16384, maximum + 1 - len(body)))
            remaining = remaining_time()
            if not piece:
                break
            if len(body) + len(piece) > maximum:
                raise ValueError('OAuth response too large')
            body.extend(piece)
    except Exception as exc:
        if timed_out.is_set():
            raise TimeoutError('OAuth response deadline exceeded') from exc
        raise
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise TimeoutError('OAuth response deadline exceeded')
    return json.loads(body.decode('utf-8'))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _DeadlineHTTPSHandler(HTTPSHandler):
    def __init__(self, active_conns):
        super().__init__()
        self.active_conns = active_conns

    def do_open(self, http_class, req, **kwargs):
        def tracked_connection(*args, **options):
            conn = http_class(*args, **options)
            self.active_conns.append(conn)
            return conn

        return super().do_open(tracked_connection, req, **kwargs)


def _close_connections(active_conns):
    for conn in list(active_conns):
        sock = getattr(conn, 'sock', None)
        if sock is not None:
            # A response file can keep the descriptor alive during header reads.
            with suppress(Exception):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(Exception):
                sock.close()
        with suppress(Exception):
            conn.close()


def _open_with_deadline(opener, req, deadline, active_conns):
    done = threading.Event()
    lock = threading.Lock()
    abandoned = False
    outcome = None

    def discard(result):
        if hasattr(result, 'close'):
            with suppress(Exception):
                result.close()
        _close_connections(active_conns)

    def worker():
        nonlocal outcome
        try:
            result = opener.open(req, timeout=min(15.0, remaining))
        except Exception as exc:
            result = exc
        # Transfer ownership exactly once, even if open finishes as wait expires.
        with lock:
            if not abandoned:
                outcome = result
                done.set()
                return
        discard(result)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('OAuth response deadline exceeded')
    threading.Thread(target=worker, daemon=True).start()
    wait_budget = deadline - time.monotonic()
    if wait_budget > 0 and done.wait(wait_budget) and time.monotonic() < deadline:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    with lock:
        abandoned = True
    discard(outcome)
    raise TimeoutError('OAuth response deadline exceeded')


def save(grant):
    with tempfile.NamedTemporaryFile(mode='w', dir=DIR, delete=False) as f:
        json.dump(grant, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, DIR / 'grant.json')


def sync(owner, access, scope='', expires=0):
    proc = subprocess.run(
        ['docker','exec','-i','-w','/app','ikarao-agent','timeout','-k','5s','65s',
         'python','-B','scripts/sync_zoom_user_history.py','--once-stdin'],
        input=json.dumps({'owner':owner,'access':access,'scope':scope,'expires':expires}).encode(), timeout=75)
    return proc.returncode


def run():
    grant = json.loads((DIR / 'grant.json').read_text())
    if not valid_scopes(grant['scope']) or not grant['confidential']:
        raise ValueError('unexpected grant')
    if not grant.get('access_token') or time.time()+90 >= grant['expires']:
        credentials = grant['client_id']+':'+(DIR/'oauth-client-secret').read_text().strip()
        req = Request('https://zoom.us/oauth/token',
            data=urlencode({'grant_type':'refresh_token','refresh_token':grant['refresh_token']}).encode(),
            headers={'Authorization':'Basic '+base64.b64encode(credentials.encode()).decode(),
                     'Accept-Encoding': 'identity'})
        try:
            deadline = time.monotonic() + OAUTH_DEADLINE
            active_conns = []
            opener = build_opener(ProxyHandler({}), NoRedirect(), _DeadlineHTTPSHandler(active_conns))
            with _open_with_deadline(opener, req, deadline, active_conns) as response:
                updated = _read_limited_json(response, maximum=OAUTH_MAX_BYTES, deadline=deadline)
        except HTTPError as exc:
            if exc.code in (400,401,403):
                sync(grant['owner'],'')
            raise
        part = updated['access_token'].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
        scopes = updated.get('scope', '')
        if (not hmac.compare_digest(claims.get('uid',''),grant['owner']) or not valid_scopes(scopes)
                or not set(scopes.split()) <= set(grant['scope'].split())):
            sync(grant['owner'],'')
            raise ValueError('unexpected renewed member grant')
        grant.update(scope=scopes,access_token=updated['access_token'],refresh_token=updated['refresh_token'],
                     expires=time.time()+int(updated['expires_in']))
        save(grant)
    result = sync(grant['owner'],grant['access_token'],grant['scope'],grant['expires'])
    if result == 77:
        grant.pop('access_token',None)
        save(grant)
    return result


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(run())
    except Exception as exc:
        print('802 personal history sync failed:', type(exc).__name__)
        raise SystemExit(1)
