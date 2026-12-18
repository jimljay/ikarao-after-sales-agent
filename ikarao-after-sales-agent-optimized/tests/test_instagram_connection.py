import base64
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from app import instagram_connection as ig, main, review_routes
from app.meta_messaging import ENDPOINT
import test_meta_messaging


class InstagramConnection(unittest.TestCase):
    def setUp(self):
        self.fx = test_meta_messaging.MetaConnection()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.origin = 'https://workbench.invalid'
        self.client = TestClient(main.app, base_url=self.origin, headers={'Origin': self.origin})
        self.client.cookies.set(review_routes.COOKIE, 'local-review-session')
        self.fx.user['role'] = 'admin'
        settings = patch.dict(os.environ, META_APP_ID='123', META_INSTAGRAM_ID='456',
                              META_GRAPH_VERSION='v27.0', META_IG_LOGIN_CONFIG_ID='789',
                              META_CALLBACK_URL=self.origin + ENDPOINT,
                              META_PAGE_TOKEN_FILE=os.environ['META_VERIFY_TOKEN_FILE'],
                              MAILBOX_TOKEN_KEY=base64.urlsafe_b64encode(b't'*32).decode())
        settings.start()
        self.addCleanup(settings.stop)
        self.scope = sorted(ig.SCOPES)
        self.account = {'id':'456', 'username':ig.BRAND}
        self.subscription = {'app_id':'123', 'subscribed_fields':list(ig.MESSAGE_FIELDS)}
        self.provider = patch.object(ig, 'graph', side_effect=self.graph)
        self.calls = self.provider.start()
        self.addCleanup(self.provider.stop)

    def graph(self, version, method, path, params, token=None):
        if path == 'oauth/access_token':
            return {'access_token':'test-unified-grant'}
        if path == 'debug_token':
            return {'data':{'is_valid':True, 'app_id':'123', 'scopes': self.scope}}
        self.assertEqual(token, 'test-unified-grant')
        if path == 'me/assigned_instagram_accounts':
            if params.get('after') == 'second':
                return {'data':[self.account]}
            return {'data':[], 'paging':{'next':'unused', 'cursors':{'after':'second'}}}
        self.assertEqual(path, '456/subscribed_apps')
        if method == 'POST':
            self.assertEqual(params['subscribed_fields'].split(',')[:2], list(ig.MESSAGE_FIELDS))
            return {'success':True}
        self.assertEqual(params['fields'], 'app_id,subscribed_fields')
        return {'data':[self.subscription]}

    def attempt(self):
        response = self.client.post(ig.ROOT+'/connect')
        self.assertEqual(response.status_code, 200, response.text)
        q = parse_qs(urlsplit(response.json()['url']).query)
        self.assertEqual(q['redirect_uri'], [self.origin+ig.CALLBACK])
        self.assertEqual(q['config_id'], ['789'])
        return {'state':q['state'][0], 'code':'synthetic-oauth-code'}

    def test_session_and_once_only(self):
        body = self.attempt()
        self.fx.user['role'] = 'staff'
        self.assertEqual(self.client.post(ig.CALLBACK, json=body).status_code, 403)
        self.fx.user['role'] = 'admin'
        self.client.cookies.set(review_routes.COOKIE, 'different')
        self.assertEqual(self.client.post(ig.CALLBACK, json=body).status_code, 409)
        self.client.cookies.set(review_routes.COOKIE, 'local-review-session')
        self.assertEqual(self.client.post(ig.CALLBACK, json=body).json(), {'ok':True})
        self.assertEqual(self.client.post(ig.CALLBACK, json=body).status_code, 409)
        self.assertNotIn('test-unified-grant', str(self.fx.records()))
        self.assertEqual(ig.token_for(ig.active_grant()), 'test-unified-grant')

    def test_expired_replaced_wrong_brand_and_partial_failure(self):
        first = self.attempt()
        second = self.attempt()
        self.assertEqual(self.client.post(ig.CALLBACK, json=first).status_code, 409)
        self.fx.db._atomic(ig.KEY, lambda old: (dict(old, until=0), None))
        self.assertEqual(self.client.post(ig.CALLBACK, json=second).status_code, 409)
        self.assertEqual(self.calls.call_count, 0)
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 200)
        original = ig.active_grant()
        self.account['username'] = 'other'
        self.calls.reset_mock()
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 409)
        self.assertFalse(any(c.args[1] == 'POST' for c in self.calls.call_args_list))
        self.account['username'] = ig.BRAND
        self.subscription['subscribed_fields'] = []
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 502)
        self.assertEqual(ig.active_grant(), original)
        self.scope.append('ads_management')
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 409)

    def test_subscription_must_match_target_app_and_exact_messages_field(self):
        for row in (
            {'id':'123', 'subscribed_fields':['messages']},
            {'app_id':'999', 'id':'123', 'subscribed_fields':['messages']},
            {'app_id':'123', 'subscribed_fields':['message_reactions']},
            {'app_id':'123', 'subscribed_fields':'messages'},
        ):
            with self.subTest(row=row):
                self.subscription = row
                result = self.client.post(ig.CALLBACK, json=self.attempt())
                self.assertEqual(result.status_code, 502)
                self.assertIsNone(ig.active_grant())
        self.subscription = {'app_id':123, 'subscribed_fields':list(ig.MESSAGE_FIELDS)}
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 200)
        self.assertEqual(ig.token_for(ig.active_grant()), 'test-unified-grant')

    def test_manual_retry_requires_admin_and_reuses_staged_grant(self):
        endpoint = ig.ROOT + '/resubscribe'
        self.assertEqual(self.client.post(endpoint).status_code, 409)
        self.assertEqual(self.calls.call_count, 0)
        self.subscription['subscribed_fields'] = ['messages', 'messaging_seen']
        self.assertEqual(self.client.post(ig.CALLBACK, json=self.attempt()).status_code, 502)
        self.assertIsNone(ig.active_grant())
        self.assertNotIn('test-unified-grant', str(self.fx.records()))
        self.calls.reset_mock()
        self.fx.user['role'] = 'staff'
        self.assertEqual(self.client.post(endpoint).status_code, 403)
        self.fx.user['role'] = 'admin'
        self.assertEqual(self.client.post(endpoint, headers={'origin':'https://other.invalid'}).status_code, 403)
        self.assertEqual(self.calls.call_count, 0)

        def update_subscription(version, method, path, params, token):
            data = self.graph(version, method, path, params, token)
            if method == 'POST':
                self.assertEqual(params['subscribed_fields'], 'messages,messaging_postbacks,messaging_seen')
                self.subscription['subscribed_fields'] = params['subscribed_fields'].split(',')
            return data

        self.calls.side_effect = update_subscription
        repaired = self.client.post(endpoint).json()
        self.assertTrue(repaired['subscription_posted'])
        self.assertEqual(repaired['fields_verified'], sorted(self.subscription['subscribed_fields']))
        self.assertEqual(ig.token_for(ig.active_grant()), 'test-unified-grant')
        self.calls.reset_mock()
        self.assertFalse(self.client.post(endpoint).json()['subscription_posted'])
        self.assertEqual(self.calls.call_count, 1)
        self.assertEqual(self.calls.call_args.args[1:3], ('GET', '456/subscribed_apps'))

    def test_mixed_signed_arrays_read_only_standby_and_primary_upgrade(self):
        stamp = int(time.time()*1000)
        def event(mid, recipient='456'):
            return dict(sender={'id':'test-peer'}, recipient={'id':recipient}, timestamp=stamp,
                        message={'mid':mid, 'text':'fixture'})
        def post(primary, standby):
            body = json.dumps(dict(object='instagram', entry=[dict(id='envelope-id', messaging=primary,
                                                                   standby=standby)])).encode()
            sign = hmac.digest(self.fx.key, body, 'sha256').hex()
            self.assertEqual(self.client.post(ENDPOINT, content=body,
                             headers={'x-hub-signature-256':'sha256='+sign}).status_code, 200)
        post([event('a')], [event('a'), event('b'), event('x','wrong-brand')])
        path = '/review/social/threads/' + self.client.get('/review/social/threads').json()['items'][0]['id']
        self.assertEqual({m['id'] for m in self.client.get(path).json()['messages']}, {'a', 'b'})
        self.assertEqual(self.client.post(path+'/preview', json={'text':'fixture reply','view_version':self.client.get(path).json()['view_version']}).status_code, 409)
        post([event('b')], [event('b')])
        self.assertEqual(len(self.client.get(path).json()['messages']), 2)
        self.assertEqual(self.client.post(path+'/preview', json={'text':'fixture reply','view_version':self.client.get(path).json()['view_version']}).status_code, 200)
