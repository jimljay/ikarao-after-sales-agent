"""802 inbound history is a separate permission from recording access."""
import hashlib
import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

SCOPE = 'phone:read:list_call_logs'
HISTORY_URL = 'https://api.zoom.us/v2/phone/users/me/call_history'
START = datetime(2026, 12, 15, 16, tzinfo=timezone.utc)
LABELS = {
    'answered': '已接', 'accepted': '已接', 'picked_up': '已接', 'connected': '已接',
    'no_answer': '未接', 'ring_timeout': '未接', 'busy': '忙线未接', 'abandoned': '对方放弃',
    'voicemail': '转入语音信箱', 'rejected': '已拒接', 'canceled': '已取消',
}

def key(target):
    return 'zoom802_history_' + hashlib.sha256(json.dumps(target).encode()).hexdigest()

def utc(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')

def clean(row, target, start, end):
    if (row.get('direction') != 'inbound' or str(row.get('callee_ext_number')) != '802'
            or row.get('callee_ext_type') != 'user'):
        return None
    email = (row.get('callee_email') or '').casefold()
    if (row.get('callee_user_id') and row['callee_user_id'] != target[2]) or (email and email != 'cs@ikarao.com'):
        return None
    eid = row.get('call_element_id')
    if not isinstance(eid,str) or not eid or len(eid)>160:
        raise ValueError('missing call element id')
    ts = datetime.fromisoformat(row['start_time'].replace('Z','+00:00'))
    if ts.tzinfo is None:
        raise ValueError('timestamp without timezone')
    if not start <= ts <= end:
        return None
    peer = row.get('caller_did_number') or ''
    if row.get('hide_caller_id') or not re.fullmatch(r'[+\d ()-]{2,40}',peer):
        peer = ''
    record_id = row.get('recording_id') or ''
    identity = next(((name, row[name]) for name in ('call_history_uuid','call_id','call_element_id')
                     if isinstance(row.get(name),str) and 0<len(row[name])<=160),None)
    return dict(key='zoom_history_'+hashlib.sha256(json.dumps([*target,*identity]).encode()).hexdigest(),
                date_time=utc(ts), caller_number=peer, result=LABELS.get(row.get('result'),'来电'),
                call_id=row.get('call_id') or '', recording_id=record_id, metadata_only=True)

def reconcile(fetch, store, target, now):
    """The caller must have verified 802's user-level token; commit only after all pages."""
    end = datetime.fromtimestamp(now,timezone.utc)
    start = max(START,end-timedelta(days=28))
    params = {'from':utc(start),'to':utc(end),'directions':'inbound','page_size':100}
    rows, seen = {},set()
    for _ in range(64):
        page = fetch(HISTORY_URL,params)
        if not isinstance(page.get('call_elements'),list):
            raise ValueError('missing user call elements')
        for raw in page['call_elements']:
            item = clean(raw,target,start,end)
            if item:
                previous = rows.get(item['key'])
                if previous:
                    # A transfer or a second ring can yield several 802 elements
                    # in one call. Include the earliest ring and prefer an actual answer.
                    first = min(previous['date_time'],item['date_time'])
                    if (previous['result']=='已接',bool(previous['recording_id']),previous['date_time']) > (item['result']=='已接',bool(item['recording_id']),item['date_time']):
                        item = previous.copy()
                    item['date_time'] = first
                rows[item['key']] = item
        cursor = page.get('next_page_token')
        if not cursor:break
        if cursor in seen:raise ValueError('repeated page token')
        seen.add(cursor);params={**params,'next_page_token':cursor}
    else:raise ValueError('incomplete pagination')
    # Keep the latest 1000, below the Firestore single-document limit.
    items=sorted(rows.values(),key=lambda r:r['date_time'],reverse=True)[:1000]
    def replace(old):
        if old and old.get('synced_at',0)>now:return None,0
        previous={r['key'] for r in (old or {}).get('rows',[])}
        return dict(kind='zoom802_history',synced_at=now,rows=items),len(set(r['key'] for r in items)-previous)
    return store._atomic(key(target),replace)

def merge(history, recordings, fields, now=None):
    allowed=[r for r in recordings if not r.get('restricted')]
    items={r['key']:{k:r[k] for k in fields if k in r} for r in allowed}
    if history and 0 <= (time.time() if now is None else now)-history.get('synced_at',0) < 600:
        rows=history['rows']
        by_recording={r['recording_id']:r for r in recordings if r.get('recording_id')}
        by_call={r['call_id']:r for r in recordings if r.get('call_id')}
        count_media=Counter(r.get('call_id') for r in recordings)
        count_calls=Counter(r.get('call_id') for r in rows)
        for row in rows:
            rid,cid=row['recording_id'],row['call_id']
            match=by_recording.get(rid) if rid else None
            if not rid and cid and count_media[cid]==count_calls[cid]==1:
                match=by_call[cid]
            if match and not match.get('restricted'):
                items[match['key']]['result']=row['result']
                continue
            item={k:row[k] for k in ('key','date_time','caller_number','result','metadata_only')}
            item['media_state']='录音受限' if match else ('录音尚未就绪' if rid else '无可用录音')
            items[item['key']]=item
    return sorted(items.values(),key=lambda r:r.get('date_time',''),reverse=True)
