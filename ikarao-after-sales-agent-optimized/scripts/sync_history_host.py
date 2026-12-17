"""Refresh only the selected 802 member grant on the host. Pass access over stdin."""
import base64
import hmac
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

DIR = Path('/opt/ikarao-zoom-802/user-history-private')
SCOPE = 'phone:read:list_call_logs'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def save(grant):
    with tempfile.NamedTemporaryFile(mode='w', dir=DIR, delete=False) as f:
        json.dump(grant, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, DIR / 'grant.json')


def sync(owner, access):
    proc = subprocess.run(
        ['docker','exec','-i','-w','/app','ikarao-agent','timeout','-k','5s','65s',
         'python','-B','scripts/sync_zoom_user_history.py','--once-stdin'],
        input=json.dumps({'owner':owner,'access':access}).encode(), timeout=75)
    return proc.returncode


def run():
    grant = json.loads((DIR / 'grant.json').read_text())
    if grant['scope'] != SCOPE or not grant['confidential']:
        raise ValueError('unexpected grant')
    if not grant.get('access_token') or time.time()+90 >= grant['expires']:
        credentials = grant['client_id']+':'+(DIR/'oauth-client-secret').read_text().strip()
        req = Request('https://zoom.us/oauth/token',
            data=urlencode({'grant_type':'refresh_token','refresh_token':grant['refresh_token']}).encode(),
            headers={'Authorization':'Basic '+base64.b64encode(credentials.encode()).decode()})
        try:
            with build_opener(ProxyHandler({}),NoRedirect()).open(req,timeout=15) as response:
                updated = json.load(response)
        except HTTPError as exc:
            if exc.code in (400,401,403):
                sync(grant['owner'],'')
            raise
        part = updated['access_token'].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
        if not hmac.compare_digest(claims.get('uid',''),grant['owner']) or set(updated['scope'].split()) != {SCOPE}:
            sync(grant['owner'],'')
            raise ValueError('unexpected renewed member grant')
        grant.update(access_token=updated['access_token'],refresh_token=updated['refresh_token'],
                     expires=time.time()+int(updated['expires_in']))
        save(grant)
    result = sync(grant['owner'],grant['access_token'])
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
