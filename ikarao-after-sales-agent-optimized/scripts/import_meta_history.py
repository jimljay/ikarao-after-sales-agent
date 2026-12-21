"""Import existing Page-linked private messages; Graph calls are read-only."""
import argparse
import fcntl
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.instagram_content import GRAPH_FIELDS, kinds
from app.social_inbox import assets, db, save_message

FIELDS = 'id,created_time,from{id},to{id},message,attachments{mime_type}'


class HistoricalRecords:
    """Reuse the live model while keeping history out of webhook delivery evidence."""
    _WRITABLE = ('social-message:', 'social-thread:')
    _READABLE = _WRITABLE + ('ig-outbound-display:',)

    def __init__(self, store):
        self.store = store

    def get(self, key):
        if not key.startswith(self._READABLE):
            raise ValueError('Unexpected read category')
        return self.store.get(key)

    def _atomic(self, key, update):
        if key.startswith('social-evidence:'):
            return None
        if not key.startswith(self._WRITABLE):
            raise ValueError('Unexpected write category')
        return self.store._atomic(key, update)

    def _atomic_multi(self, keys, update):
        keys = list(keys)
        if all(key.startswith('social-evidence:') for key in keys):
            return None
        if not all(key.startswith(self._READABLE) for key in keys):
            raise ValueError('Unexpected write category')

        def checked_update(rows):
            # Keep the transaction's lazy lookup for linked Instagram messages.
            new_map, result = update(rows)
            if new_map is not None:
                for key, value in new_map.items():
                    if value is not None and not key.startswith(self._WRITABLE):
                        raise ValueError('Unexpected write category')
            return new_map, result

        return self.store._atomic_multi(keys, checked_update)


class GraphFailure(Exception):
    def __init__(self, status, code=None, subcode=None):
        super().__init__(f'HTTP={status} code={code} subcode={subcode}')
        self.code = code


def read(client, path, params=None):
    for attempt in range(3):
        try:
            response = client.get(path, params=params) if params is not None else client.get(path)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            if attempt == 2:
                raise GraphFailure('transport') from None
        else:
            if response.is_success and 'error' not in data:
                return data
            error = data.get('error', {})
            failure = GraphFailure(response.status_code, error.get('code'), error.get('error_subcode'))
            if attempt == 2 or (failure.code not in (-2, 1, 2, 4, 17, 32, 613) and response.status_code < 500):
                raise failure
        time.sleep(2 ** attempt)


def pages(client, first):
    page = first
    seen = set()
    while True:
        if not isinstance(page.get('data'), list):
            raise GraphFailure('invalid-data')
        yield page['data']
        link = page.get('paging', {}).get('next')
        if not link:
            return
        target = httpx.URL(link)
        if target.scheme != 'https' or target.host != 'graph.facebook.com' or target.port not in (None, 443) or target.userinfo:
            raise GraphFailure('unexpected-pagination-host')
        # Pagination can include an access token. The client's Authorization header suffices.
        target = target.copy_remove_param('access_token')
        marker = hashlib.sha256(str(target).encode()).digest()
        if marker in seen:
            raise GraphFailure('repeated-pagination')
        seen.add(marker)
        page = read(client, target)


def convert(channel, asset, page, msg):
    mid = msg.get('id')
    sender = (msg.get('from') or {}).get('id')
    recipients = [r.get('id') for r in (msg.get('to') or {}).get('data', [])]
    owners = {asset, page}
    if not mid or not sender or len(recipients) != 1:
        return None
    recipient = recipients[0]
    if not recipient or ((sender in owners) == (recipient in owners)):
        return None
    inbound = recipient in owners
    try:
        stamp = datetime.fromisoformat(msg['created_time'].replace('Z', '+00:00'))
    except (KeyError, ValueError):
        return None
    if stamp.tzinfo is None:
        return None
    types = [(r.get('mime_type') or 'attachment').split('/')[0]
             for r in (msg.get('attachments') or {}).get('data', [])]
    extra = {}
    if channel == 'instagram':
        extra = dict(content_types=kinds(msg), withdrawn=msg.get('is_deleted') is True)
    return dict(**extra, channel='page' if channel == 'facebook' else 'instagram', asset_id=asset,
                peer_id=sender if inbound else recipient, direction='inbound' if inbound else 'outbound',
                text=msg.get('message') or '', attachment_types=types, message_id=mid,
                timestamp_ms=int(stamp.timestamp() * 1000))


def collect(client, channel, node, page, asset, store, counters, cutoff_ms):
    fields = GRAPH_FIELDS if channel == 'instagram' else FIELDS
    platform = 'messenger' if channel == 'facebook' else 'instagram'
    params = {'platform': platform, 'limit': 20 if channel == 'facebook' else 1,
              'fields': f'id,messages.limit(25){{{fields}}}'}
    first = read(client, node + '/conversations', params)
    for batch in pages(client, first):
        for conversation in batch:
            counters['conversations_returned'] += 1
            messages = conversation.get('messages')
            if messages is None:
                messages = read(client, conversation['id'] + '/messages', {'fields': fields, 'limit': 25})
            for group in pages(client, messages):
                for message in group:
                    counters['messages_returned'] += 1
                    record = convert(channel, asset, page, message)
                    if record is None:
                        counters['unresolved_identity_or_time'] += 1
                    elif record['timestamp_ms'] >= cutoff_ms:
                        counters['after_cutoff'] += 1
                    else:
                        save_message(store, record)
                        counters['processed'] += 1
        print(channel, 'progress', json.dumps(counters, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('channel', choices=('facebook', 'instagram'))
    parser.add_argument('--before', required=True, help='Timezone-qualified ISO timestamp')
    parser.add_argument('--instagram-node', choices=('page','instagram'), default='page')
    args = parser.parse_args()
    cutoff = datetime.fromisoformat(args.before)
    if cutoff.tzinfo is None:
        parser.error('Time zone is required')
    lock_path = Path('/tmp') / ('ikarao-meta-history-' + args.channel + '.lock')
    lock = lock_path.open('a')
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.exit(2, 'A history import for this channel is already running.\n')
    targets = assets()
    page, asset = targets['facebook'], targets[args.channel]
    version = os.environ['META_GRAPH_VERSION']
    if not page.isdecimal() or not asset.isdecimal() or not re.fullmatch(r'v\d+\.\d+', version):
        parser.error('Invalid configured assets or Graph version')
    if args.channel == 'instagram' and args.instagram_node == 'instagram':
        from app import instagram_connection as ig
        application, _, configured_asset, version, _ = ig.configuration()
        grant = ig.active_grant()
        if not grant or grant.get('app') != application or grant.get('asset') != configured_asset or configured_asset != asset:
            parser.error('No matching active Instagram grant')
        token = ig.token_for(grant)
    else:
        token = Path(os.environ['META_PAGE_TOKEN_FILE']).read_text().strip()
    counters = Counter()
    node = asset if args.channel == 'instagram' and args.instagram_node == 'instagram' else page
    with httpx.Client(base_url=f'https://graph.facebook.com/{version}/', follow_redirects=False,
                      trust_env=False, headers={'Authorization':'Bearer '+token}, timeout=45) as client:
        collect(client, args.channel, node, page, asset, HistoricalRecords(db()), counters,
                int(cutoff.timestamp()*1000))
    print(args.channel, 'complete', json.dumps(counters,sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except GraphFailure as exc:
        sys.exit('Graph read incomplete: ' + str(exc))
    except Exception as exc:
        sys.exit('Import incomplete: ' + type(exc).__name__)
