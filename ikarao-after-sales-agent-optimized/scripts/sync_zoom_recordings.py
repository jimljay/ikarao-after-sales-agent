"""Continuously reconcile the configured 802 inbound automatic recordings, using existing Zoom credentials."""
import hashlib
import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx

from app.zoom_phone import channel_target, store_events, timestamp
from app.zoom_phone_media import limited, media_id, request, token

DAY = 86400
ROOT = 'https://api.zoom.us/v2/phone/'


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class ListError(Exception):
    def __init__(self, status, delay=0):
        self.status = status
        self.delay = delay


def fetch_json(transport, headers, path):
    response = request(transport, 'GET', ROOT + path, headers)
    try:
        if response.status_code != 200:
            retry = response.headers.get('retry-after', '')
            raise ListError(response.status_code, int(retry) if retry.isdecimal() else 0)
        return json.loads(limited(response, 2 * 1024 * 1024))
    finally:
        response.close()


def pages(get, start, end):
    params = dict(owner_type='user', recording_type='Automatic', page_size=100,
                  **{'from': iso(start), 'to': iso(end)})
    seen = set()
    while True:
        result = get('recordings?' + urlencode(params))
        rows = result.get('recordings', [] if result.get('total_records') == 0 else None)
        if not isinstance(rows, list):
            raise ValueError('invalid recording page')
        yield from rows
        next_token = result.get('next_page_token')
        if not next_token:
            return
        if not isinstance(next_token, str) or next_token in seen:
            raise ValueError('invalid page cursor')
        seen.add(next_token)
        params['next_page_token'] = next_token


def matches(row, target, start, end):
    owner = row.get('owner') or {}
    accepted = row.get('accepted_by') or {}
    when = timestamp(row.get('date_time'))
    return (row.get('direction') == 'inbound' and row.get('recording_type') == 'Automatic'
            and (owner.get('type'), owner.get('id'), str(owner.get('extension_number'))) == (*target[1:], '802')
            and str(accepted.get('extension_number', '802')) == '802'
            and when is not None and start <= when <= end
            and isinstance(row.get('id'), str) and bool(row['id']))


def exact_detail_permission(get, row, target, start, end):
    element = row.get('call_element_id')
    if not isinstance(element, str) or not element:
        return None
    try:
        detail = get('call_element/' + quote(element, safe='') + '/recording')
    except ListError as exc:
        if exc.status in (403, 404):
            return None
        raise
    if detail.get('id') == row['id'] and matches(detail, target, start, end):
        return False if detail.get('soft_deleted') is True else detail['owner'].get('has_access_permission')
    return None


def reconcile(get, store, target, start, end, check_details, new_from):
    counts = Counter()
    for row in pages(get, start, end):
        if not matches(row, target, start, end):
            continue
        counts['eligible'] += 1
        key = 'zoom_recording_' + hashlib.sha256(json.dumps([*target, row['id']]).encode()).hexdigest()
        previous = store.get(key)
        if row.get('soft_deleted') is True:
            # Never create a workbench recording from a deleted item. Close existing access.
            def restrict(current):
                if current and not current.get('restricted'):
                    return {**current, 'restricted': True}, None
                return None, None
            store._atomic(key, restrict)
            counts['deleted'] += 1
            continue
        if timestamp(row['date_time']) < new_from and not previous:
            continue
        permission = row['owner'].get('has_access_permission')
        # The admin list and signed media URLs alone do not establish the owner's permission.
        pending = not previous or previous.get('kind') == 'zoom_access_pending'
        if permission is not False and (check_details or (
                permission is True and (pending or previous.get('restricted')))):
            detail_permission = exact_detail_permission(get, row, target, start, end)
            if type(detail_permission) is bool or (previous and previous.get('restricted')):
                permission = detail_permission
        if pending and type(permission) is not bool:
            # Keep a private receipt under the same ID. The regular signed ingress can still
            # supersede it if a delayed webhook arrives. No playable record is created.
            pending_row = {'kind': 'zoom_access_pending', 'date_time': row['date_time']}
            store._atomic(key, lambda old: (pending_row if old is None else None, None))
            counts['pending_permission'] += 1
            continue
        item = dict(row, owner=dict(row['owner']))
        if permission is False:
            item['owner']['has_access_permission'] = False
        if previous and previous.get('restricted') and permission is True:
            # Require an unchanged restricted snapshot. A concurrent provider event wins.
            def grant(current):
                if current == previous:
                    return {**current, 'restricted': False}, True
                return None, False
            store._atomic(key, grant)
        fields = []
        for kind, field, url in [('audio', 'audio_ready', 'download_url'),
                                 ('transcript', 'transcript_ready', 'transcript_download_url')]:
            if media_id(row.get(url), kind):
                fields.append(field)
        for field in fields or ['recording_listed']:
            store_events(*target, field, [item], start)
        current = store.get(key)
        counts['new' if previous is None else 'changed' if current != previous else 'matched'] += 1
        if current.get('restricted'):
            counts['restricted'] += 1
    return dict(counts)


def sync(get, store, target, initial, now):
    identity = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    key = 'zoom-802-poll:' + identity
    state = store.get(key) or {'kind': 'zoom_poll'}
    if state.get('retry_at', 0) > now:
        return {'backoff': True}
    if 'history_floor' not in state:
        known_dates = [timestamp(r.get('date_time')) for r in store.zoom_recordings(*target)]
        state['history_floor'] = min([initial] + [d for d in known_dates if d is not None])
    try:
        # Check recent arrivals even during a long outage. Rotate old windows separately
        # to discover delayed media and recheck per-record access after a policy change.
        recent = max(initial, now - DAY)
        counts = {'recent': reconcile(get, store, target, recent, now, False, initial)}
        if state.get('history_due', 0) <= now or state.get('access_review_version') != 2:
            cursor = state.get('history_cursor', state['history_floor']) if state.get('access_review_version') == 2 else state['history_floor']
            if cursor >= now:
                cursor = state['history_floor']
            end = min(cursor + DAY * 3, now)
            counts['review'] = reconcile(get, store, target, cursor, end, True, initial)
            state.update(history_cursor=end if end < now else state['history_floor'], history_due=now + 900, access_review_version=2)
        state.update(completed_at=now, counts=counts, failures=0, retry_at=0)
    except Exception as exc:
        failures = min(state.get('failures', 0) + 1, 7)
        delay = max(min(3600, 30 * 2 ** failures), getattr(exc, 'delay', 0))
        state.update(failures=failures, retry_at=now + delay)
        store._atomic(key, lambda _: (state, None))
        raise
    store._atomic(key, lambda _: (state, None))
    return counts


def main():
    from app.main import base_operations
    target = channel_target()
    if not target or os.environ.get('ZOOM_PHONE_EXTENSION') != '802':
        raise RuntimeError('802 binding unavailable')
    store = base_operations()
    with httpx.HTTPTransport(trust_env=False, retries=0) as transport:
        def get(path):
            return fetch_json(transport, {'Authorization': 'Bearer ' + token(transport)}, path)
        print(json.dumps(sync(get, store, target, timestamp(os.environ['ZOOM_PHONE_START_AT']), int(time.time()))))


if __name__ == '__main__':
    try:
        main()
    except ListError as error:
        raise SystemExit('Zoom poll deferred: HTTP ' + str(error.status)) from None
    except Exception as error:
        # A transport exception can contain a private cursor, never log its string.
        raise SystemExit('Zoom poll deferred: ' + type(error).__name__) from None
