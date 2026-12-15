"""Short-lived service sessions for the two operator-configured read-only lookups."""
import json
import os
import socket
import stat
import time
from contextlib import contextmanager, suppress

import httpcore
import httpx
from httpcore._backends.sync import SyncStream, map_exceptions


def _bounded_timeout(deadline, timeout, error):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise error('deadline')
    return remaining if timeout is None else min(timeout, remaining)


class _DeadlineStream(httpcore.NetworkStream):
    """Share one budget across all reads, including partial HTTP headers."""

    def __init__(self, inner, deadline):
        self._inner = inner
        self._deadline = deadline

    def read(self, max_bytes, timeout=None):
        timeout = _bounded_timeout(self._deadline, timeout, httpcore.ReadTimeout)
        return self._inner.read(max_bytes, timeout=timeout)

    def write(self, buffer, timeout=None):
        timeout = _bounded_timeout(self._deadline, timeout, httpcore.WriteTimeout)
        return self._inner.write(buffer, timeout=timeout)

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        timeout = _bounded_timeout(self._deadline, timeout, httpcore.ConnectTimeout)
        stream = self._inner.start_tls(ssl_context, server_hostname=server_hostname, timeout=timeout)
        return _DeadlineStream(stream, self._deadline)

    def close(self):
        self._inner.close()

    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)


class _DeadlineBackend(httpcore.SyncBackend):
    def __init__(self, deadline):
        self._deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        _bounded_timeout(self._deadline, timeout, httpcore.ConnectTimeout)
        with map_exceptions({socket.timeout: httpcore.ConnectTimeout, OSError: httpcore.ConnectError}):
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            # socket.create_connection would reuse the full timeout for each address.
            for family, socktype, proto, _, sockaddr in addresses:
                attempt_timeout = _bounded_timeout(self._deadline, timeout, httpcore.ConnectTimeout)
                sock = None
                try:
                    sock = socket.socket(family, socktype, proto)
                    if local_address is not None:
                        sock.bind((local_address, 0))
                    sock.settimeout(attempt_timeout)
                    sock.connect(sockaddr)
                except OSError as exc:
                    if sock is not None:
                        with suppress(OSError):
                            sock.close()
                    last_error = exc
                    continue
                try:
                    for option in socket_options or ():
                        sock.setsockopt(*option)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    return _DeadlineStream(SyncStream(sock), self._deadline)
                except BaseException:
                    with suppress(OSError):
                        sock.close()
                    raise
            if not addresses:
                raise OSError('getaddrinfo returned no addresses')
            raise last_error


def deadline_transport(deadline):
    transport = httpx.HTTPTransport(trust_env=False, retries=0)
    # httpx 0.28 / httpcore 1.0 expose the sync backend only through the pool.
    if hasattr(transport, '_pool'):
        transport._pool._network_backend = _DeadlineBackend(deadline)
    return transport


def attach_deadline(client, deadline, transport=None):
    """Configure the client before its first request, preserving an injected mock."""
    current = getattr(client, '_transport', None)
    if isinstance(transport, httpx.MockTransport) and not isinstance(current, httpx.MockTransport):
        if current is not None:
            current.close()
        client._transport = transport
    elif hasattr(current, '_pool'):
        current._pool._network_backend = _DeadlineBackend(deadline)


class LoginError(Exception):
    pass


def account(prefix):
    if prefix=='COMPANY_SN_PRODUCTION' and os.getenv('COMPANY_SN_PRODUCTION_CREDENTIAL_FILE'):
        path=os.environ['COMPANY_SN_PRODUCTION_CREDENTIAL_FILE']
        if not os.path.isabs(path):
            return None
        try:
            fd=os.open(path,os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd,'rb') as stream:
                info=os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or
                        info.st_mode & 0o377 or info.st_size>16384):
                    return None
                record=json.loads(stream.read(16385))
            pair=record['username'],record['password']
            return pair if all(isinstance(v,str) and v.strip() for v in pair) else None
        except (OSError,KeyError,TypeError,ValueError,RecursionError):
            return None
    username = os.environ.get(prefix + '_USERNAME', '')
    password = os.environ.get(prefix + '_PASSWORD', '')
    return (username, password) if username and password else None


def cache_identity(static_key, prefix):
    if static_key:
        return static_key
    pair = account(prefix)
    return json.dumps(pair) if pair else ''


@contextmanager
def service_headers(client, origin, *, system, static_key='', deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 10.0
    metabase = system == 'metabase'
    if static_key:
        yield {'X-API-Key' if metabase else 'Authorization': static_key}
        return
    pair = account('METABASE' if metabase else 'COMPANY_SN_PRODUCTION')
    if not pair:
        raise LoginError('missing_service_authorization')
    path = '/api/session' if metabase else '/login'
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException('deadline')
    with client.stream('POST', origin + path, json={'username': pair[0], 'password': pair[1]},
                       headers={'Accept-Encoding': 'identity'}, timeout=max(0.1, min(3.0, remaining))) as response:
        if response.status_code == 429:
            raise LoginError('rate_limited')
        if response.status_code in (400, 401, 403):
            raise LoginError('permission_denied')
        if response.status_code != 200 or response.headers.get('content-encoding', 'identity').lower() != 'identity':
            raise LoginError('authentication_unavailable')
        body = bytearray()
        chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
        for chunk in chunks:
            if time.monotonic() > deadline:
                raise httpx.TimeoutException('deadline')
            if len(body) + len(chunk) > 16384:
                raise LoginError('authentication_unavailable')
            body.extend(chunk)
    payload = json.loads(body)
    if not metabase and payload.get('code') != 200:
        raise LoginError('permission_denied')
    token = payload.get('id' if metabase else 'token')
    if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
        raise LoginError('authentication_required')
    headers = {'X-Metabase-Session': token} if metabase else {'Authorization': 'Bearer ' + token}
    try:
        yield headers
    finally:
        if time.monotonic() <= deadline + 1.0:
            try:
                with client.stream('DELETE' if metabase else 'POST',
                                   origin + ('/api/session' if metabase else '/logout'),
                                   headers={**headers, 'Accept-Encoding': 'identity'},
                                   timeout=min(1.0, max(0.2, deadline - time.monotonic()))):
                    pass
            except httpx.HTTPError:
                # Only this independently created session can be affected. Discard it locally.
                pass
