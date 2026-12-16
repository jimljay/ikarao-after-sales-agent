"""Read the selected Page, linked IG account and app subscriptions, never conversations."""
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.meta_messaging import ALIAS, ENDPOINT, secret
from app.social_inbox import assets, db, subscription_key

def graph_rows(client, path, token, fields=None):
    result = []
    params = {'fields': fields} if fields else {}
    seen = set()
    while True:
        data = graph_object(client, path, token, params)
        if not isinstance(data.get('data'), list):
            raise ValueError('invalid response')
        result.extend(data['data'])
        paging = data.get('paging', {})
        if not paging.get('next'):
            return result
        cursor = paging.get('cursors', {}).get('after')
        if not cursor or cursor in seen:
            raise ValueError('invalid cursor')
        seen.add(cursor)
        params['after'] = cursor


def graph_object(client, path, token, params):
    response = client.get(path, params=params, headers={'Authorization': 'Bearer ' + token})
    response.raise_for_status()
    return response.json()


def verify(client, app_id, page_id, ig_id, page_token, app_token, callback):
    page = graph_object(client, page_id, page_token, {'fields': 'id,instagram_business_account{id}'})
    page_match = page.get('id') == page_id
    ig_match = bool(ig_id) and (page.get('instagram_business_account') or {}).get('id') == ig_id
    installed = graph_rows(client, page_id + '/subscribed_apps', page_token, 'id,subscribed_fields')
    fields = next((a.get('subscribed_fields', []) for a in installed if a.get('id') == app_id), [])
    hooks = graph_rows(client, app_id + '/subscriptions', app_token)
    output = {}
    for obj, channel in [('page', 'facebook'), ('instagram', 'instagram')]:
        asset_match = page_match and (obj == 'page' or ig_match)
        field_enabled = any(
            h.get('object') == obj and h.get('active') is True and h.get('callback_url') == callback
            and any((f.get('name') if isinstance(f, dict) else f) == 'messages' for f in h.get('fields', []))
            for h in hooks
        )
        installed_for_asset = 'messages' in fields if obj == 'page' else bool(fields)
        output[channel] = dict(asset_verified=asset_match, app_messages_subscription=field_enabled,
                               page_subscription=installed_for_asset,
                               subscription_status='subscribed' if asset_match and field_enabled and installed_for_asset
                               else 'not_subscribed')
    return output


def run():
    app_id = os.environ['META_APP_ID']
    targets = assets()
    version = os.environ['META_GRAPH_VERSION']
    callback = os.environ['META_CALLBACK_URL']
    parsed = urlsplit(callback)
    if (not re.fullmatch(r'v\d+\.\d+', version) or not app_id.isdecimal()
            or not targets['facebook'].isdecimal() or parsed.scheme != 'https' or not parsed.hostname
            or parsed.path not in (ENDPOINT,ALIAS) or parsed.query or parsed.fragment):
        raise ValueError('invalid configuration')
    page_token = secret('META_PAGE_TOKEN_FILE').decode('ascii')
    app_token = app_id + '|' + secret('META_APP_SECRET_FILE').decode('ascii')
    with httpx.Client(base_url=f'https://graph.facebook.com/{version}/', timeout=12) as client:
        result = verify(client, app_id, targets['facebook'], targets['instagram'], page_token, app_token, callback)
    for channel, record in result.items():
        if targets[channel]:
            db()._atomic(subscription_key(channel, targets[channel]), lambda _: (
                dict(record, kind='social-subscription', checked_at=int(time.time())), None))
        print(channel, record)


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        sys.exit('Subscription check incomplete: ' + type(exc).__name__)
