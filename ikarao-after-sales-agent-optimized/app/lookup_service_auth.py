"""Short-lived service sessions for the two operator-configured read-only lookups."""
import json
import os
import stat
from contextlib import contextmanager

import httpx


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
def service_headers(client, origin, *, system, static_key=''):
    metabase = system == 'metabase'
    if static_key:
        yield {'X-API-Key' if metabase else 'Authorization': static_key}
        return
    pair = account('METABASE' if metabase else 'COMPANY_SN_PRODUCTION')
    if not pair:
        raise LoginError('missing_service_authorization')
    path = '/api/session' if metabase else '/login'
    response = client.post(origin + path, json={'username': pair[0], 'password': pair[1]})
    if response.status_code == 429:
        raise LoginError('rate_limited')
    if response.status_code in (400, 401, 403):
        raise LoginError('permission_denied')
    if response.status_code != 200 or len(response.content) > 16384:
        raise LoginError('authentication_unavailable')
    payload = response.json()
    if not metabase and payload.get('code') != 200:
        raise LoginError('permission_denied')
    token = payload.get('id' if metabase else 'token')
    if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
        raise LoginError('authentication_required')
    headers = {'X-Metabase-Session': token} if metabase else {'Authorization': 'Bearer ' + token}
    try:
        yield headers
    finally:
        try:
            if metabase:
                client.delete(origin + '/api/session', headers=headers)
            else:
                client.post(origin + '/logout', headers=headers)
        except httpx.HTTPError:
            # Only this independently created session can be affected. Discard it locally.
            pass
