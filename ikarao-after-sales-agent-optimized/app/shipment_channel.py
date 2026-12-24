"""Read only the SN and original shipment channel of Metabase question 210."""
import json
import os
import time
from urllib.parse import urlsplit

import httpx

from app import lookup_service_auth, purchase_channels
from app.company_device_lookup import queryable_serial, scoped_lookup


CHANNELS = {'亚马逊', '独立站', '沃尔玛', *purchase_channels.OPTIONS}
MAX_ROWS = 200
MAX_BYTES = 65536
_DEFAULT_HTTP_TRANSPORT = httpx.HTTPTransport


def result(status, reason='', **fields):
    return {'status': status, **({'reason': reason} if reason else {}), **fields}


def extract(payload, serial):
    if payload.get('status') != 'completed':
        return result('error', 'query_failed')
    data = payload['data']
    columns = [col['name'] for col in data['cols']]
    if sorted(columns) != ['channel', 'sn']:
        return result('error', 'unexpected_columns')
    rows = data['rows']
    if not isinstance(rows, list) or data.get('rows_truncated') or len(rows) > MAX_ROWS:
        return result('error', 'incomplete_result')
    sn_index, channel_index = columns.index('sn'), columns.index('channel')
    values = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            return result('error', 'unexpected_response')
        if row[sn_index] != serial:
            continue
        value = row[channel_index]
        if value is not None and not isinstance(value, str):
            return result('error', 'unexpected_response')
        if value and value.strip():
            values.add(value)
    if not values:
        return result('not_found', 'no_nonblank_channel')
    channels = sorted(values & CHANNELS)
    if not channels:
        return result('unrecognized', 'unmapped_channel')
    return result('found', channels=channels, channel='、'.join(channels), question_id=210)


def fetch(cfg, serial, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 10.0
    # The saved question returns raw rows. Project only these fields and check
    # the case of every returned SN again regardless of database collation.
    if not queryable_serial(serial):
        return result('unavailable', 'no_confirmed_serial')
    sn = ['field', 'sn', {'base-type': 'type/Text'}]
    channel = ['field', 'channel', {'base-type': 'type/Text'}]
    query = {'database': 5, 'type': 'query', 'query': {
        'source-table': 'card__210', 'fields': [sn, channel],
        'filter': ['and', ['=', sn, serial], ['not-empty', channel]], 'limit': MAX_ROWS + 1}}
    try:
        with httpx.Client(trust_env=False, timeout=3, follow_redirects=False) as client:
            # Client keeps its own import of HTTPTransport. Honor an overridden
            # public factory without creating a second pool on ordinary requests.
            transport = None
            if httpx.HTTPTransport is not _DEFAULT_HTTP_TRANSPORT:
                transport = lookup_service_auth.deadline_transport(deadline + 1.0)
            lookup_service_auth.attach_deadline(client, deadline + 1.0, transport=transport)
            with lookup_service_auth.service_headers(client,cfg['origin'],system='metabase',
                    static_key=os.getenv('METABASE_API_KEY',''), deadline=deadline) as auth:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return result('error', 'timeout')
                with client.stream('POST', cfg['origin'] + '/api/dataset', json=query, headers={
                        **auth, 'Accept-Encoding': 'identity'}, timeout=max(0.1, min(3.0, remaining))) as response:
                    if time.monotonic() > deadline:
                        return result('error', 'timeout')
                    if response.status_code in (401, 403):
                        return result('error', 'permission_denied')
                    if response.status_code not in (200,202):
                        return result('error', 'rate_limited' if response.status_code == 429 else 'upstream_error')
                    if response.headers.get('content-encoding','identity').lower() != 'identity':
                        return result('error', 'unexpected_response')
                    content = bytearray()
                    chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
                    for chunk in chunks:
                        if time.monotonic() > deadline:
                            return result('error', 'timeout')
                        if len(content) + len(chunk) > MAX_BYTES:
                            return result('error', 'incomplete_result')
                        content.extend(chunk)
                    return extract(json.loads(content), serial)
    except lookup_service_auth.LoginError as exc:
        return result('error', str(exc))
    except httpx.TimeoutException:
        return result('error', 'timeout')
    except (httpx.HTTPError, httpx.InvalidURL):
        return result('error', 'connection_failed')
    except (ValueError, TypeError, KeyError, AttributeError):
        return result('error', 'unexpected_response')


def remember_channels(db, key, response):
    """Keep report evidence on the ticket after an empty result; preserve current query status."""
    db.execute('CREATE TABLE IF NOT EXISTS shipment_channel_evidence '
               '(scope TEXT PRIMARY KEY, channels TEXT NOT NULL, observed_at REAL NOT NULL)')
    if response.get('status') == 'found':
        observed = time.time()
        db.execute('INSERT OR REPLACE INTO shipment_channel_evidence VALUES (?,?,?)',
                   (key, json.dumps(response['channels']), observed))
        return {**response, 'observed_at': observed}
    if response.get('status') == 'not_found' or response.get('reason') in {
            'timeout', 'rate_limited', 'connection_failed', 'upstream_error'}:
        prior = db.execute('SELECT channels,observed_at FROM shipment_channel_evidence WHERE scope=?',(key,)).fetchone()
        if prior:
            channels = json.loads(prior[0])
            return {**response, 'channels':channels, 'channel':'、'.join(channels), 'retained':True,
                    'observed_at':prior[1], 'question_id':210}
    return response


def lookup(store, view, email, require_archived=None, *, stored_only=False, archived_worker=False):
    raw = os.getenv('METABASE_SHIPMENT_CONFIG')
    if not raw:
        return result('unconfigured')
    try:
        cfg = json.loads(raw)
        origin = urlsplit(cfg['origin'])
        scope = cfg['mailbox_ids']
        if (not origin.hostname or origin.username is not None or origin.password is not None
                or origin.port == 0 or origin.query or origin.fragment or origin.path
                or not (origin.scheme == 'https' or origin.scheme == 'http'
                        and (origin.hostname in {'localhost','127.0.0.1','::1'} or
                             cfg['origin']=='http://192.168.201.148:3000' and cfg.get('approved_private_route') is True))
                or not isinstance(scope, list) or not scope or not all(isinstance(i,str) and i for i in scope)):
            return result('unconfigured', 'invalid_configuration')
    except (ValueError, KeyError, TypeError):
        return result('unconfigured', 'invalid_configuration')
    key = lookup_service_auth.cache_identity(os.getenv('METABASE_API_KEY'), 'METABASE')
    if not key:
        return result('unconfigured','missing_service_authorization')
    return scoped_lookup(store,view,email,cfg,key,'metabase-210-channel-v2',fetch,result,
                         require_archived=require_archived,project_result=remember_channels,
                         stored_only=stored_only,archived_worker=archived_worker)


def supplement(profile, inquiry, thread_id, shipment):
    summary = profile['product_summary']
    if ((shipment.get('status') != 'found' and not shipment.get('retained'))
            or shipment.get('serial_number') != summary.get('serial_number')
            or shipment.get('message_id') != inquiry.get('latest_message_id')):
        return
    manual = profile.get('sources', {}).get('channel', {})
    sources = profile['product_summary_sources']
    source = sources.get('channel', {})
    # This is a projection over local evidence. Never save report values as a manual edit.
    base = source.get('base_value', summary.get('channel', ''))
    base_source = source.get('base_source', source)
    if not base and not profile.get('fields',{}).get('channel') and manual.get('method') == 'manual' and manual.get('thread_id') in (None, '', thread_id):
        return  # An explicit clear is a decision, too.
    if 'channel' in profile['ambiguous_fields'] and base_source.get('method') != 'manual':
        base, base_source = '', {}
    reported = [v for v in shipment.get('channels', [shipment.get('channel')]) if v in CHANNELS]
    if not reported:
        return
    summary['channel'] = purchase_channels.categories(base, *reported)
    sources['channel'] = {
        'method': 'metabase_shipment', 'question_id': 210, 'thread_id': thread_id,
        'message_id': shipment['message_id'], 'serial_number': shipment['serial_number'],
        'retained': bool(shipment.get('retained')), 'observed_at': shipment.get('observed_at'),
        'base_value': base, 'base_source': base_source, 'reported_values': list(dict.fromkeys(reported))}
