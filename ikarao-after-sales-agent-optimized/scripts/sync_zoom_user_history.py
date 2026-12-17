"""Run in a single-writer timer with a provisioned user-grant directory."""
import base64
import fcntl
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.zoom_user_history import SCOPE, key, reconcile
from app.zoom_phone import channel_target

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
        response=client.post('https://zoom.us/oauth/token',data=form,auth=auth)
        if response.status_code in (400,401,403):invalidate()
        response.raise_for_status()
        updated=response.json()
        # The access token came directly from Zoom. Fail closed if the subject
        # cannot be confirmed from this token representation.
        part=updated['access_token'].split('.')[1]
        claims=json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
        if not hmac.compare_digest(claims.get('uid',''),target[2]) or set(updated.get('scope','').split())!={SCOPE}:
            invalidate();raise ValueError('grant identity changed')
        grant.update(access_token=updated['access_token'],refresh_token=updated['refresh_token'],expires=now+int(updated['expires_in']))
        write_private(path,grant)
    def fetch(url,params):
        r=client.get(url,params=params,headers={'Authorization':'Bearer '+grant['access_token']})
        if r.status_code in (401,403):
            invalidate()
            grant.pop('access_token',None);write_private(path,grant)
        r.raise_for_status()
        return r.json()
    return reconcile(fetch,store,target,now)

def read_once(client, store, target, access, expected_owner, now):
    if not target or os.getenv('ZOOM_PHONE_EXTENSION') != '802' or target[2] != expected_owner:
        raise ValueError('incorrect target')
    def invalidate():
        store._atomic(key(target), lambda old: (dict(kind='zoom802_history', synced_at=now, rows=[]), None))
    if not access:
        invalidate()
        return 0
    def fetch(url, params):
        response = client.get(url, params=params, headers={'Authorization': 'Bearer ' + access})
        if response.status_code in (401,403):
            invalidate()
        response.raise_for_status()
        return response.json()
    return reconcile(fetch, store, target, now)

if __name__=='__main__':
    from app.main import base_operations
    os.umask(0o077)
    if sys.argv[1:] == ['--once-stdin']:
        request = json.load(sys.stdin)
        try:
            with httpx.Client(timeout=15,trust_env=False,follow_redirects=False) as client:
                added = read_once(client, base_operations(), channel_target(), request['access'], request['owner'], time.time())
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
