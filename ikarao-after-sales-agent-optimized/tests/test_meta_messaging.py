import hmac
import json
import os
import tempfile
import time

import httpx
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import main, review_routes
from app.meta_messaging import ENDPOINT
from app.operations import OperationsStore


class MetaConnection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name, 'verify')
        token.write_bytes(b'fixture-verify')
        secret = Path(tmp.name, 'secret')
        self.key = b'fixture-signing-key'
        secret.write_bytes(self.key)
        env = patch.dict(os.environ, META_PAGE_ID='page1', META_INSTAGRAM_ID='ig1', HUMAN_SEND_ENABLED='true',
                         META_VERIFY_TOKEN_FILE=str(token), META_APP_SECRET_FILE=str(secret))
        env.start()
        self.addCleanup(env.stop)
        self.db = OperationsStore('sqlite', str(Path(tmp.name, 'state.db')))
        self.addCleanup(self.db.close)
        store = patch.object(main, 'base_operations', return_value=self.db)
        store.start()
        self.addCleanup(store.stop)
        self.client = TestClient(main.app)
        self.client.headers.update({'origin': 'http://testserver'})
        self.user = {'id': 'fixture-staff', 'role': 'staff'}
        auth = patch.object(review_routes, 'users')
        auth.start().return_value.session.side_effect = lambda _: self.user
        self.addCleanup(auth.stop)

    def test_verify_exact_token(self):
        params = {'hub.mode': 'subscribe', 'hub.challenge': '123', 'hub.verify_token': 'fixture-verify'}
        response = self.client.get(ENDPOINT, params=params)
        self.assertEqual((response.status_code, response.text), (200, '123'))
        params['hub.verify_token'] = 'incorrect'
        self.assertEqual(self.client.get(ENDPOINT, params=params).status_code, 403)

    def deliver(self, channel='page', asset='page1', peer='visitor', echo=False, signature=True, recipient=None, mid='fixture-mid', stamp=12345):
        event = {'sender': {'id': asset if echo else peer}, 'recipient': {'id': recipient or (peer if echo else asset)},
                 'message': {'mid': mid, 'is_echo': echo, 'text': 'fixture-inbox'}, 'timestamp': stamp}
        body = json.dumps({'object': channel, 'entry': [{'id': asset, 'messaging': [event]}]}).encode()
        digest = hmac.digest(self.key, body, 'sha256').hex() if signature else '0' * 64
        return self.client.post(ENDPOINT, content=body, headers={'x-hub-signature-256': 'sha256=' + digest})

    def records(self):
        return [json.loads(data) for data, in self.db._conn.execute('SELECT data FROM operations')]

    def test_signed_assets_duplicate_and_echo(self):
        for _ in range(2):
            self.assertEqual(self.deliver().status_code, 200)
            self.assertEqual(self.deliver('instagram', 'ig1', echo=True).status_code, 200)
        listing = self.client.get('/review/social/threads?view=history').json()
        self.assertEqual({(x['channel'], x['status']) for x in listing['items']},
                         {('facebook', 'pending'), ('instagram', 'replied')})
        self.assertEqual(len(listing['items']), 2)
        for thread in listing['items']:
            detail = self.client.get('/review/social/threads/' + thread['id']).json()
            self.assertEqual([m['text'] for m in detail['messages']], ['fixture-inbox'])

    def test_only_selected_assets_and_verified_requests(self):
        self.assertEqual(self.deliver(signature=False).status_code, 403)
        self.assertEqual(self.deliver(asset='other-page').status_code, 200)
        self.assertEqual(self.deliver(recipient='wrong-page').status_code, 200)
        with patch.dict(os.environ, META_INSTAGRAM_ID=''):
            self.assertEqual(self.deliver('instagram', 'ig1').status_code, 503)
        with patch.dict(os.environ, META_APP_SECRET_FILE=''):
            self.assertEqual(self.deliver().status_code, 503)
        self.assertEqual(self.records(), [])

    def test_origin_channel_preview_confirm_and_idempotent_receipt(self):
        root = '/review/social'
        stamp = int(time.time() * 1000) - 1000
        for channel, asset, peer in [('page', 'page1', 'psid'), ('instagram', 'ig1', 'igsid')]:
            self.assertEqual(self.deliver(channel, asset, peer, stamp=stamp).status_code, 200)
        tokenfile = os.environ['META_VERIFY_TOKEN_FILE']
        with patch.dict(os.environ, META_GRAPH_VERSION='v27.0', META_PAGE_TOKEN_FILE=tokenfile,
                        META_FACEBOOK_TEST_PEERS='psid', META_INSTAGRAM_TEST_PEERS='igsid'):
            listing = self.client.get(root + '/threads').json()['items']
            with patch('app.social_inbox.httpx.Client') as graph:
                post = graph.return_value.__enter__.return_value.post
                for thread in listing:
                    route = root + '/threads/' + thread['id']
                    preview = self.client.post(route + '/preview', json={'text': 'Fixture reply'})
                    self.assertEqual(preview.status_code, 200, preview.text)
                    token = {'token': preview.json()['token']}
                    self.user['id'] = 'other-fixture'
                    self.assertEqual(self.client.post(route + '/reply', json=token).status_code, 403)
                    self.user['id'] = 'fixture-staff'
                    receipt = {'recipient_id': thread['peer_id'], 'message_id': 'reply-mid'}
                    post.return_value = httpx.Response(200, json=receipt, request=httpx.Request('POST', 'https://fixture.invalid'))
                    for _ in range(2):
                        sent = self.client.post(route + '/reply', json=token)
                        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'reply-mid'})
                    url, = post.call_args.args
                    self.assertTrue(url.endswith('/page1/messages'))
                    payload = post.call_args.kwargs['json']
                    self.assertEqual(payload['recipient']['id'], thread['peer_id'])
                    self.assertEqual(payload.get('messaging_type'), 'RESPONSE' if thread['channel']=='facebook' else None)
                    self.assertEqual(self.client.get(route).json()['messages'][-1]['direction'], 'outbound')
                self.assertEqual(post.call_count, 2)
            self.assertEqual(self.client.get(root + '/threads').json()['items'], [])
            self.assertEqual(len(self.client.get(root + '/threads?view=replied').json()['items']), 2)
            statuses = self.client.get(root + '/status').json()['channels']
            for state in statuses.values():
                self.assertTrue(state['inbound_verified'] and state['reply_verified'])
                self.assertEqual(state['subscription_status'], 'unknown')

    def test_old_window_actor_origin_changed_and_unknown(self):
        self.deliver()
        root = '/review/social/threads'
        thread = self.client.get(root).json()['items'][0]
        route = root + '/' + thread['id']
        with patch.dict(os.environ, META_GRAPH_VERSION='v27.0', META_PAGE_TOKEN_FILE=os.environ['META_VERIFY_TOKEN_FILE']):
            text = {'text': 'test'}
            self.assertEqual(self.client.post(route+'/preview', json=text).status_code, 409)
            stamp = int(time.time()*1000) - 100
            self.deliver(mid='recent', stamp=stamp)
            self.assertEqual(self.client.post(route+'/preview', json=text, headers={'origin':'https://fixture.invalid'}).status_code, 403)
            def token():
                return {'token': self.client.post(route+'/preview', json=text).json()['token']}
            previous = token()
            self.deliver(mid='newer', stamp=stamp+2)
            with patch('app.social_inbox.graph_send', side_effect=httpx.ReadTimeout('fixture')) as sender:
                self.assertEqual(self.client.post(route+'/reply', json=previous).status_code, 409)
                with patch.dict(os.environ, META_FACEBOOK_TEST_PEERS='different'):
                    self.assertEqual(self.client.post(route+'/preview', json=text).status_code, 403)
                current = token()
                self.assertEqual(self.client.post(route+'/reply', json=current).status_code, 502)
                self.assertEqual(self.client.post(route+'/reply', json=current).status_code, 409)
                self.assertEqual(self.client.post(route+'/reply', json=token()).status_code, 409)
                self.assertEqual(sender.call_count, 1)
            with patch.dict(os.environ, META_PAGE_ID='someone-else'):
                self.assertEqual(self.client.get(route).status_code, 404)
                self.assertEqual(self.client.get(root).json()['items'], [])
            self.user['id'] = 'operator'
            self.assertEqual(self.client.get(root).status_code, 403)

    def test_readonly_subscription_check_is_specific_to_app_object_and_page(self):
        from scripts.check_meta_subscriptions import verify
        callback = 'https://fixture.invalid/webhooks/meta-messaging'
        responses = {
            '/page1': {'id': 'page1', 'instagram_business_account': {'id': 'ig1'}},
            '/page1/subscribed_apps': {'data': [{'id': 'app', 'subscribed_fields': ['messages']}]},
            '/app/subscriptions': {'data': [
                {'object': 'page', 'active': True, 'callback_url': callback, 'fields': [{'name': 'messages'}]},
                {'object': 'instagram', 'active': True, 'callback_url': callback + '-old', 'fields': ['messages']}]},
        }
        def serve(request):
            self.assertEqual(request.method, 'GET')
            self.assertNotIn('access_token', request.url.params)
            return httpx.Response(200, json=responses[request.url.path])
        with httpx.Client(base_url='https://fixture.invalid/', transport=httpx.MockTransport(serve)) as client:
            result = verify(client, 'app', 'page1', 'ig1', 'page-fixture', 'app-fixture', callback)
            self.assertEqual(result['facebook']['subscription_status'], 'subscribed')
            self.assertTrue(result['instagram']['asset_verified'])
            self.assertEqual(result['instagram']['subscription_status'], 'not_subscribed')
