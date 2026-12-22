"""Read ordinary Instagram attachments through the authenticated workbench."""
from collections import OrderedDict
from datetime import datetime
import hashlib
import http.client
import re
from threading import Lock
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from fastapi import HTTPException
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from app import instagram_connection as ig
from app.instagram_content import items

UNAVAILABLE = 'Instagram 暂未提供可预览的媒体，或地址已失效。'
LIMIT = 128 * 1024 * 1024
TYPES = {'image', 'video'}
BLOCKED = {'ephemeral', 'unsupported', 'story_mention', 'story_reply', 'share'}
MIME = {'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif',
        'video/mp4', 'video/webm', 'video/quicktime'}
_lock = Lock()
_cache = OrderedDict()


def cached(key):
    with _lock:
        entry = _cache.get(key)
        if entry and entry[0] > time.monotonic():
            return entry[1]
        _cache.pop(key, None)


def remember(key, value, ttl):
    with _lock:
        _cache[key] = time.monotonic() + ttl, value
        _cache.move_to_end(key)
        if len(_cache) > 256:
            _cache.popitem(last=False)
    return value


def ordinary(row):
    types = set(row.get('content_types') or []) | set(row.get('attachment_types') or [])
    return bool(not row.get('withdrawn') and types & TYPES and not types & BLOCKED)


def pages(get, path, params):
    params = dict(params, limit=100)
    seen = set()
    for _ in range(12):
        page = get(path, params)
        if not isinstance(page.get('data'), list):
            break
        yield from page['data']
        paging = page.get('paging') or {}
        if not paging.get('next'):
            return
        cursor = (paging.get('cursors') or {}).get('after')
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        params['after'] = cursor
    raise HTTPException(424, UNAVAILABLE)


def graph_identity(get, thread, row, grant_key, local_unique):
    asset, peer = thread['asset_id'], thread['peer_id']
    src, dst = (peer, asset) if row['direction']=='inbound' else (asset, peer)
    second = row['timestamp_ms']//1000
    key = ('timeline', grant_key, thread['id'])
    timeline = cached(key)
    if timeline is None or (second, src, dst) not in timeline:
        conversations = pages(get, asset+'/conversations', {'user_id':peer, 'platform':'instagram',
                              'fields':'id,participants{id}'})
        cid = next((c['id'] for c in conversations if not (c.get('participants',{}).get('paging') or {}).get('next')
                    and {p.get('id') for p in items(c.get('participants'))} == {asset,peer}), None)
        if not cid:
            raise HTTPException(424, UNAVAILABLE)
        timeline = {}
        for m in pages(get, quote(cid,safe='')+'/messages', {'fields':'id,created_time,from{id},to{id}'}):
            to = items(m.get('to'))
            sender = (m.get('from') or {}).get('id')
            if len(to)!=1 or {sender,to[0].get('id')}!={asset,peer}:
                continue
            when = datetime.fromisoformat(m['created_time'].replace('Z','+00:00'))
            if when.tzinfo is None:
                continue
            timeline.setdefault((int(when.timestamp()), sender, to[0]['id']),set()).add(m['id'])
        remember(key, timeline, 60)
    candidates = timeline.get((second,src,dst),set())
    if row['id'] in candidates:
        return row['id']
    if len(candidates)==1 and local_unique():
        return next(iter(candidates))
    raise HTTPException(424, UNAVAILABLE)


def cdn_url(value):
    if not isinstance(value,str) or len(value)>16384 or any(ord(ch)<33 or ord(ch)==127 for ch in value):
        return None
    try:
        u = urlsplit(value)
        host = u.hostname or ''
        if (u.scheme=='https' and u.username is None and u.password is None and u.port in (None,443)
                and not u.fragment and (host.endswith(('.fbcdn.net','.cdninstagram.com')) or
                host in ('lookaside.fbsbx.com','lookaside.instagram.com','lookaside.facebook.com'))):
            return value
    except ValueError:
        pass
    return None


def attachments(thread, row, local_unique, *, refresh=False):
    if not ordinary(row) or thread.get('channel')!='instagram':
        raise HTTPException(404)
    app, _, asset, version, _ = ig.configuration()
    grant = ig.active_grant() or {}
    if thread['asset_id']!=asset or grant.get('asset')!=asset or grant.get('app')!=app:
        raise HTTPException(403, 'Instagram 账号授权已变化。')
    token = ig.token_for(grant)
    # A replacement grant invalidates every cached result from its predecessor.
    grant_key = (asset, grant['cipher'])
    key = ('attachments',grant_key,thread['id'],row['id'])
    previous = cached(key)
    if previous and not refresh:
        mid, media = previous
        if mid!=row['id'] and not local_unique():
            raise HTTPException(424, UNAVAILABLE)
        return media
    def get(path,params):
        return ig.graph(version,'GET',path,params,token)
    try:
        mid = graph_identity(get,thread,row,grant_key,local_unique)
        msg = get(quote(mid,safe=''), {'fields':'id,created_time,from{id},to{id},is_unsupported,attachments{id,image_data,video_data}'})
        src,dst = (thread['peer_id'],asset) if row['direction']=='inbound' else (asset,thread['peer_id'])
        if (msg.get('id')!=mid or msg.get('is_unsupported') or msg.get('is_deleted')
                or (msg.get('from') or {}).get('id')!=src or [r.get('id') for r in items(msg.get('to'))]!=[dst]
                or int(datetime.fromisoformat(msg['created_time'].replace('Z','+00:00')).timestamp())!=row['timestamp_ms']//1000):
            raise HTTPException(424, UNAVAILABLE)
        media = {}
        parts = items(msg.get('attachments'))
        for item in parts:
            for kind in ('image','video'):
                data = item.get(kind+'_data') or {}
                url = cdn_url(data.get('url'))
                if not url:
                    continue
                # The IG Message node can omit attachment.id even when explicitly requested.
                ids = parse_qs(urlsplit(url).query).get('asset_id', [])
                identity = item.get('id') or (ids[0] if len(ids)==1 else None)
                if not identity and len(parts)==1:
                    identity = 'single'
                if isinstance(identity,str):
                    ref = hashlib.sha256((mid+':'+kind+':'+identity).encode()).hexdigest()
                    media[ref] = (kind, url, cdn_url(data.get('preview_url')) or (url if kind=='image' else None))
    except (KeyError, ValueError, TypeError, AttributeError, HTTPException):
        raise HTTPException(424, UNAVAILABLE) from None
    if not media:
        raise HTTPException(424, UNAVAILABLE)
    remember(key,(mid,media),120)
    return media


def serve(url, kind, byte_range, user_agent=None):
    if byte_range and not re.fullmatch(r'bytes=(?:\d{1,12}-\d{0,12}|-\d{1,12})',byte_range):
        raise HTTPException(416)
    for _ in range(4):
        if not cdn_url(url):
            break
        u = urlsplit(url)
        conn = http.client.HTTPSConnection(u.hostname,timeout=12)
        try:
            headers = {'Accept':'image/*' if kind=='image' else 'video/*'}
            if byte_range:
                start, end = byte_range[6:].split('-')
                if kind=='video' and start and not end:
                    end = str(int(start) + 8 * 1024 * 1024 - 1)
                headers['Range'] = 'bytes='+start+'-'+end
            # Meta negotiates these links by browser type. Relay only the requesting
            # browser's user agent, without forwarding its cookies or credentials.
            if user_agent and re.fullmatch(r'[ -~]{1,512}',user_agent):
                headers['User-Agent'] = user_agent
            conn.request('GET',u.path+('?'+u.query if u.query else ''),headers=headers)
            raw = conn.getresponse()
            if raw.status in (301,302,303,307,308):
                url = urljoin(url,raw.getheader('Location') or '')
                conn.close()
                continue
            mime = (raw.getheader('Content-Type') or '').partition(';')[0].lower().strip()
            length = raw.getheader('Content-Length','')
            if (raw.status not in (200,206) or mime not in MIME or not mime.startswith(kind+'/') or
                    not length.isdecimal() or not 0<int(length)<=LIMIT):
                break
            response_headers = {'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
                                'Content-Security-Policy':"default-src 'none'; sandbox",
                                'Cross-Origin-Resource-Policy':'same-origin','Content-Length':length}
            if raw.status==206:
                interval = raw.getheader('Content-Range') or ''
                match = re.fullmatch(r'bytes (\d{1,15})-(\d{1,15})/(\d{1,15})', interval)
                if not match:
                    break
                first,last,total = map(int,match.groups())
                if not (first<=last<total and last-first+1==int(length)):
                    break
                response_headers['Content-Range'] = interval
            if raw.status==206 or raw.getheader('Accept-Ranges')=='bytes':
                response_headers['Accept-Ranges']='bytes'
            def chunks():
                try:
                    while chunk:=raw.read(64*1024):
                        yield chunk
                finally:
                    conn.close()
            return StreamingResponse(chunks(),status_code=raw.status,media_type=mime,headers=response_headers,
                                     background=BackgroundTask(conn.close))
        except (OSError, ValueError, http.client.HTTPException):
            conn.close()
            raise HTTPException(424, UNAVAILABLE) from None
    if 'conn' in locals():
        conn.close()
    raise HTTPException(424, UNAVAILABLE)
