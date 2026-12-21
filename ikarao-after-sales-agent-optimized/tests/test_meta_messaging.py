import hmac
import json
import os
import sqlite3
import tempfile
import time

import httpx
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from app import main, review_routes, social_inbox as si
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

    def withdraw(self, mid, sender='visitor', recipient='ig1'):
        event = {'timestamp': 99999, 'sender': {'id': sender}, 'recipient': {'id': recipient},
                 'message': {'mid': mid, 'is_deleted': True}}
        body = json.dumps({'object': 'instagram', 'entry': [{'id': 'ig1', 'messaging': [event]}]}).encode()
        sig = hmac.digest(self.key, body, 'sha256').hex()
        self.assertEqual(self.client.post(ENDPOINT, content=body,
                         headers={'x-hub-signature-256': 'sha256=' + sig}).status_code, 200)

    def test_withdrawn_message_survives_history_replay_and_keeps_later_preview(self):
        from app.social_inbox import save_message
        record = dict(channel='instagram', asset_id='ig1', peer_id='visitor', direction='inbound',
                      text='old private text', attachment_types=['image'], message_id='a', timestamp_ms=23)
        save_message(self.db, record)
        self.withdraw('a')
        self.withdraw('a')
        save_message(self.db, record)
        def view():
            threads = self.client.get('/review/social/threads?view=history').json()['items']
            self.assertEqual(len(threads), 1)
            return self.client.get('/review/social/threads/' + threads[0]['id']).json()
        first = view()
        self.assertEqual(first['thread']['last_message'], '[消息已撤回]')
        self.assertEqual(first['thread']['last_timestamp_ms'], 23)
        self.assertEqual([(m['text'], m['attachment_types']) for m in first['messages']],
                         [('[消息已撤回]', [])])
        self.assertNotIn('old private text', str(self.records()))
        self.deliver('instagram', 'ig1', echo=True, mid='b', stamp=24)
        self.withdraw('a')
        self.assertEqual(view()['thread']['last_message'], 'fixture-inbox')
        self.withdraw('b', sender='ig1', recipient='visitor')
        self.assertEqual(view()['thread']['status'], 'replied')
        self.assertEqual(view()['thread']['last_message'], '[消息已撤回]')

    def test_withdrawal_before_original_and_wrong_recipient(self):
        self.withdraw('x', recipient='other')
        self.assertEqual(self.records(), [])
        self.withdraw('x')
        self.assertEqual(self.client.get('/review/social/threads?view=history').json()['items'], [])
        self.deliver('instagram', 'ig1', mid='x', stamp=100)
        self.assertNotIn('fixture-inbox', str(self.records()))
        self.assertEqual(self.client.get('/review/social/threads').json()['items'][0]['last_message'],
                         '[消息已撤回]')

    def test_delayed_original_preview_cannot_restore_withdrawn_text(self):
        tid = si.digest('instagram', 'ig1', 'visitor')
        message_key = 'social-message:' + si.digest(tid, 'x')
        thread_key = 'social-thread:' + tid
        # History replay skips the independent webhook evidence counter.
        msg = dict(channel='instagram', asset_id='ig1', peer_id='visitor', direction='inbound',
                   message_id='x', text='private', timestamp_ms=25, delivery='graph_sync')
        with patch.object(self.db, '_atomic_multi', wraps=self.db._atomic_multi) as multi, \
             patch.object(self.db, '_atomic', wraps=self.db._atomic) as single:
            self.assertTrue(si.save_message(self.db, msg))
        multi.assert_called_once()
        single.assert_not_called()
        keys, original_update = multi.call_args.args
        self.assertCountEqual(keys, [message_key, thread_key])
        self.assertEqual(self.db.get(thread_key)['last_message'], 'private')
        self.withdraw('x')
        self.assertNotIn('private', str(self.records()))
        # Retry the captured updater with the post-unsend rows, then replay the event.
        self.db._atomic_multi(keys, original_update)
        self.assertNotIn('private', str(self.records()))
        si.save_message(self.db, msg)
        self.assertNotIn('private', str(self.records()))
        self.assertTrue(self.db.get(message_key)['withdrawn'])
        self.assertEqual(self.db.get(thread_key)['last_message'], '[消息已撤回]')

    def test_sqlite_message_and_thread_version_rollback_and_commit_together(self):
        tid = si.digest('facebook', 'page1', 'visitor')
        thread_key = 'social-thread:' + tid
        message_key = 'social-message:' + si.digest(tid, 'next')
        msg = dict(channel='page', asset_id='page1', peer_id='visitor', direction='inbound',
                   message_id='next', text='new text', timestamp_ms=20, delivery='graph_sync')
        si.save_message(self.db, dict(msg, message_id='first', text='old text', timestamp_ms=10))
        before = self.db.get(thread_key)
        conn = self.db._conn

        def fail_update(rows):
            rows[thread_key]['message_version'] += 1
            rows[message_key] = msg
            raise RuntimeError('updater failed')

        with self.assertRaisesRegex(RuntimeError, 'updater failed'):
            self.db._atomic_multi([message_key, thread_key], fail_update)
        self.assertFalse(conn.in_transaction)
        self.assertIsNone(self.db.get(message_key))
        self.assertEqual(self.db.get(thread_key), before)

        # Reject COMMIT after SQLite has executed the writes, leaving ROLLBACK enabled.
        def deny_commit(action, operation, *_):
            if action == sqlite3.SQLITE_TRANSACTION and operation == 'COMMIT':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                si.save_message(self.db, msg)
        finally:
            conn.set_authorizer(None)
        self.assertFalse(conn.in_transaction)
        self.assertIsNone(self.db.get(message_key))
        self.assertEqual(self.db.get(thread_key), before)

        statements = []
        conn.set_trace_callback(statements.append)
        try:
            self.assertTrue(si.save_message(self.db, msg))
        finally:
            conn.set_trace_callback(None)
        self.assertEqual([sql.split()[0] for sql in statements
                          if sql.startswith(('BEGIN', 'INSERT', 'COMMIT', 'ROLLBACK'))],
                         ['BEGIN', 'INSERT', 'INSERT', 'COMMIT'])
        self.assertEqual(self.db.get(message_key)['text'], 'new text')
        thread = self.db.get(thread_key)
        self.assertEqual((thread['last_mid'], thread['last_message']), ('next', 'new text'))
        self.assertEqual(thread['message_version'], before['message_version'] + 1)

    def test_firestore_atomic_multi_reads_linked_rows_before_any_set(self):
        cloud = Mock()
        cloud.firestore.transactional = lambda fn: fn
        client = cloud.firestore.Client.return_value
        tx = client.transaction.return_value
        events = []

        def document(key):
            def read(*, transaction):
                self.assertIs(transaction, tx)
                events.append(('get', key))
                return Mock(exists=True, to_dict=lambda: {'linked': 'receipt'})
            return Mock(key=key, get=read)

        client.collection.return_value.document.side_effect = document
        tx.set.side_effect = lambda ref, value: events.append(('set', ref.key))

        def update(rows):
            linked = rows['echo']['linked']
            return {'echo': rows['echo'], 'thread': rows['thread'], linked: rows[linked]}, 'saved'

        with patch.dict('sys.modules', {'google.cloud': cloud}):
            store = OperationsStore('firestore', '')
            self.addCleanup(store.close)
            self.assertEqual(store._atomic_multi(['echo', 'thread'], update), 'saved')
        keys = ['echo', 'thread', 'receipt']
        self.assertCountEqual(events[:3], [('get', key) for key in keys])
        self.assertCountEqual(events[3:], [('set', key) for key in keys])

    def test_verify_exact_token(self):
        params = {'hub.mode': 'subscribe', 'hub.challenge': '123', 'hub.verify_token': 'fixture-verify'}
        response = self.client.get(ENDPOINT, params=params)
        self.assertEqual((response.status_code, response.text), (200, '123'))
        params['hub.verify_token'] = 'incorrect'
        self.assertEqual(self.client.get(ENDPOINT, params=params).status_code, 403)

    def deliver(self, channel='page', asset='page1', peer='visitor', echo=False, signature=True,
                recipient=None, mid='fixture-mid', stamp=12345, text='fixture-inbox'):
        event = {'sender': {'id': asset if echo else peer}, 'recipient': {'id': recipient or (peer if echo else asset)},
                 'message': {'mid': mid, 'is_echo': echo, 'text': text}, 'timestamp': stamp}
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

    def test_channel_folders_filter_before_pagination(self):
        path = '/review/social/threads'
        for index, peer in enumerate(('first', 'second', 'third')):
            for obj, asset in [('page', 'page1'), ('instagram', 'ig1')]:
                self.deliver(obj, asset, peer=peer, mid='in-' + peer, stamp=100 + index)
        self.deliver('instagram', 'ig1', peer='first', echo=True, mid='answered', stamp=110)
        for channel, expected in [('facebook', 3), ('instagram', 2)]:
            params = dict(channel=channel, view='pending', limit=1)
            pages = [self.client.get(path, params=dict(params, offset=n)).json() for n in range(expected)]
            self.assertEqual([p['has_more'] for p in pages], [True] * (expected-1) + [False])
            rows = [p['items'][0] for p in pages]
            self.assertEqual({r['channel'] for r in rows}, {channel})
            self.assertEqual([r['peer_id'] for r in rows], ['third', 'second', 'first'][:expected])
        self.assertEqual(len(self.client.get(path, params={'view':'history'}).json()['items']), 6)
        self.assertEqual(self.client.get(path, params={'channel':'unknown'}).status_code, 422)
        with patch.dict(os.environ, META_INSTAGRAM_ID=''):
            self.assertEqual(self.client.get(path, params={'channel':'instagram'}).json(),
                             {'items': [], 'has_more': False})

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
                    preview = self.client.post(route + '/preview', json={'text': 'Fixture reply', 'view_version': self.client.get(route).json()['view_version']})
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
                text['view_version'] = self.client.get(route).json()['view_version']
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

    reply_time = 1_800_000_000

    def start_reply(self, channel='page', asset='page1'):
        self.enterContext(patch.dict(os.environ, META_GRAPH_VERSION='v27.0',
                                     META_PAGE_TOKEN_FILE=os.environ['META_VERIFY_TOKEN_FILE'],
                                     META_FACEBOOK_TEST_PEERS='visitor', META_INSTAGRAM_TEST_PEERS='visitor'))
        self.sender = self.enterContext(patch.object(si, 'graph_send', return_value='T3'))
        self.clock = self.enterContext(patch.object(si, 'time', wraps=time))
        self.clock.time.return_value = self.reply_time
        self.t1 = self.clock.time() * 1000 - 2000
        self.assertEqual(self.deliver(channel, asset, mid='T1', stamp=self.t1).status_code, 200)
        self.tid = si.digest(si.CHANNELS[channel], asset, 'visitor')
        self.route = '/review/social/threads/' + self.tid
        return self.preview_reply()

    def preview_reply(self, text='my reply'):
        version = self.client.get(self.route).json()['view_version']
        response = self.client.post(self.route + '/preview', json={'text': text, 'view_version': version})
        self.assertEqual(response.status_code, 200, response.text)
        return {'token': response.json()['token']}

    def thread(self):
        return self.db.get('social-thread:' + self.tid)

    def test_late_reply_saves_receipt_without_displacing_newer_inbound(self):
        token = self.start_reply()
        t2 = self.t1 + 1000

        def send(thread, text):
            self.assertEqual(thread['last_mid'], 'T1')
            si.save_message(self.db, dict(channel='page', asset_id='page1', peer_id='visitor',
                                         direction='inbound', text='new question', message_id='T2',
                                         timestamp_ms=t2, delivery='primary'))
            self.assertTrue(self.thread()['dispatch'])
            self.assertEqual(self.thread()['message_version'], 2)
            return 'T3'

        self.sender.side_effect = send
        result = self.client.post(self.route + '/reply', json=token)
        self.assertEqual(result.json(), {'status': 'sent', 'message_id': 'T3'})
        self.sender.assert_called_once()
        receipt = self.db.get('social-message:' + si.digest(self.tid, 'T3'))
        self.assertEqual((receipt['direction'], receipt['text']), ('outbound', 'my reply'))
        self.assertGreater(receipt['timestamp_ms'], t2)
        thread = self.thread()
        self.assertEqual(thread['message_version'], 3)
        self.assertNotIn('dispatch', thread)
        self.assertNotIn('dispatch_started_at', thread)
        self.assertEqual((thread['status'], thread['last_message'], thread['last_mid'],
                          thread['created_at'], thread['last_timestamp_ms']),
                         ('pending', 'new question', 'T2', t2, t2))

        # The receipt itself is newer than T2, even when replayed without reply_to_inbound.
        self.assert_reply_echo_preserves_complaint(t2)

    def assert_reply_echo_preserves_complaint(self, t2):
        stamp = self.clock.time() * 1000 + 2000
        self.assertEqual(self.deliver(echo=True, mid='T3', stamp=stamp, text='my reply').status_code, 200)
        receipt = self.db.get('social-message:' + si.digest(self.tid, 'T3'))
        self.assertEqual(receipt['delivery'], 'primary')
        thread = self.thread()
        self.assertEqual((thread['status'], thread['last_message'], thread['last_mid'],
                          thread['created_at'], thread['last_timestamp_ms']),
                         ('pending', 'new question', 'T2', t2, t2))
        self.sender.assert_called_once()

    def test_independent_reply_echo_after_new_complaint_keeps_it_pending(self):
        token = self.start_reply()
        sent = self.client.post(self.route + '/reply', json=token)
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'T3'})
        self.assertEqual(self.thread()['status'], 'replied')
        t2 = self.clock.time() * 1000 + 1000
        self.assertEqual(self.deliver(mid='T2', stamp=t2, text='new question').status_code, 200)
        self.assertEqual(self.thread()['last_mid'], 'T2')
        self.assert_reply_echo_preserves_complaint(t2)

    def test_native_facebook_reply_with_identical_text_answers_followup(self):
        token = self.start_reply()
        self.sender.return_value = 'R1'
        sent = self.client.post(self.route + '/reply', json=token)
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'R1'})
        t2 = self.reply_time * 1000 + 1000
        self.assertEqual(self.deliver(mid='T2', stamp=t2, text='new question').status_code, 200)
        self.assertEqual(self.thread()['status'], 'pending')
        r2 = t2 + 1000
        self.assertEqual(self.deliver(echo=True, mid='R2', stamp=r2, text='my reply').status_code, 200)
        thread = self.thread()
        self.assertEqual((thread['status'], thread['last_mid'], thread['last_message'], thread['last_timestamp_ms']),
                         ('replied', 'R2', 'my reply', r2))

    def instagram_followup_after_receipt(self):
        self.enterContext(patch.object(si.ig_history, 'after_receipt'))
        token = self.start_reply('instagram', 'ig1')
        self.sender.return_value = 'receipt-1'
        sent = self.client.post(self.route + '/reply', json=token)
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'receipt-1'})
        self.assertEqual(self.thread()['recent_replies'][-1]['mid'], 'receipt-1')
        t2 = self.reply_time * 1000 + 1000
        self.assertEqual(self.deliver('instagram', 'ig1', mid='T2', stamp=t2, text='new question').status_code, 200)
        self.assertEqual(self.thread()['status'], 'pending')
        return t2

    def deliver_late_instagram_echo(self):
        response = self.deliver('instagram', 'ig1', echo=True, mid='echo-1',
                                stamp=self.reply_time * 1000 + 3000, text='my reply')
        self.assertEqual(response.status_code, 200)
        echo = self.db.get('social-message:' + si.digest(self.tid, 'echo-1'))
        self.assertEqual(echo['delivery'], 'primary')

    def test_distinct_instagram_echo_after_receipt_keeps_followup_pending(self):
        t2 = self.instagram_followup_after_receipt()
        self.deliver_late_instagram_echo()
        thread = self.thread()
        self.assertEqual((thread['status'], thread['last_mid'], thread['last_message'], thread['last_timestamp_ms']),
                         ('pending', 'T2', 'new question', t2))

    def test_late_instagram_echo_does_not_reopen_answered_followup(self):
        self.instagram_followup_after_receipt()
        self.clock.time.return_value = self.reply_time + 2
        self.sender.return_value = 'receipt-2'
        sent = self.client.post(self.route + '/reply', json=self.preview_reply('second reply'))
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'receipt-2'})
        self.assertEqual(self.thread()['status'], 'replied')
        self.deliver_late_instagram_echo()
        thread = self.thread()
        self.assertEqual((thread['status'], thread['last_mid'], thread['last_message']),
                         ('replied', 'receipt-2', 'second reply'))

    def test_inbound_replay_repairs_populated_but_stale_thread_summary(self):
        key = 'social-thread:' + si.digest('facebook', 'page1', 'visitor')
        self.assertEqual(self.deliver(mid='T1', stamp=100).status_code, 200)
        self.assertEqual(self.deliver(echo=True, mid='R1', stamp=200, text='old reply').status_code, 200)
        stale = self.db.get(key)
        self.assertEqual((stale['status'], stale['last_mid'], stale['last_message']), ('replied', 'R1', 'old reply'))
        msg = dict(channel='page', asset_id='page1', peer_id='visitor', direction='inbound',
                   message_id='T2', timestamp_ms=300, text='new question', delivery='primary')
        self.assertIs(si.save_message(self.db, msg), True)
        self.db._atomic(key, lambda _: (stale, None))
        self.assertIs(si.save_message(self.db, msg), False)
        thread = self.db.get(key)
        self.assertEqual((thread['last_inbound_ms'], thread['last_inbound_mid']), (300, 'T2'))
        self.assertEqual((thread['status'], thread['last_mid'], thread['last_message'], thread['last_timestamp_ms']),
                         ('pending', 'T2', 'new question', 300))

    def test_outbound_replay_repairs_partial_thread_summary(self):
        tid = si.digest('facebook', 'page1', 'visitor')
        key = 'social-thread:' + tid
        msg = dict(channel='page', asset_id='page1', peer_id='visitor', direction='outbound',
                   message_id='out', timestamp_ms=12345, text='my reply', delivery='primary')
        self.assertIs(si.save_message(self.db, msg), True)
        complete = self.db.get(key)
        self.assertEqual((complete['status'], complete['last_message'], complete['last_mid']),
                         ('replied', 'my reply', 'out'))
        partial = {k: v for k, v in complete.items() if k not in ('status', 'last_message', 'last_mid')}
        self.db._atomic(key, lambda _: (partial, None))
        self.assertEqual(self.db.get(key), partial)
        self.assertIs(si.save_message(self.db, msg), False)
        self.assertEqual(self.db.get(key), complete)

    def ambiguous_reply(self):
        token = self.start_reply()
        self.sender.side_effect = httpx.ReadTimeout('fixture')
        self.assertEqual(self.client.post(self.route + '/reply', json=token).status_code, 502)
        self.sender.assert_called_once()
        dispatch = self.thread()['dispatch']
        self.assertEqual(dispatch['state'], 'unknown')
        self.assertEqual((dispatch['inbound_ms'], dispatch['inbound_mid']), (self.t1, 'T1'))
        self.assertEqual(dispatch['at'], self.clock.time())
        return dispatch

    def test_unknown_dispatch_echo_cutoff_is_inclusive(self):
        # A matching outbound already stored before T1 is inside the five-second window.
        replay = dict(echo=True, mid='replay', stamp=self.reply_time * 1000 - 3000, text='my reply')
        self.assertEqual(self.deliver(**replay).status_code, 200)
        dispatch = self.ambiguous_reply()
        cutoff = int(dispatch['at'] * 1000) - 5000
        self.assertEqual(dispatch['text_sha'], si.digest('my reply'))
        self.assertEqual(dispatch['pre_last_mid'], 'T1')
        self.assertFalse(si._resolves_unknown(dispatch, dict(direction='outbound', id='T1',
                                                            timestamp_ms=cutoff, text='my reply'), True))
        for event in (replay, dict(echo=True, mid='different', stamp=cutoff, text='another reply'),
                      dict(echo=True, mid='old', stamp=cutoff - 1, text='my reply')):
            with self.subTest(mid=event['mid']):
                self.assertEqual(self.deliver(**event).status_code, 200)
                self.assertEqual(self.thread()['dispatch'], dispatch)
        self.assertEqual(self.deliver(echo=True, mid='boundary', stamp=cutoff, text='my reply').status_code, 200)
        self.assertNotIn('dispatch', self.thread())
        self.sender.assert_called_once()

    def test_unknown_dispatch_ignores_matching_outbound_beyond_two_minutes(self):
        dispatch = self.ambiguous_reply()
        at = dispatch['at'] * 1000
        self.assertEqual(dispatch['text_sha'], si.digest('my reply'))
        self.assertEqual(self.deliver(echo=True, mid='independent', stamp=at + 180_000, text='my reply').status_code, 200)
        self.assertEqual(self.thread()['last_mid'], 'independent')
        self.assertEqual(self.thread()['dispatch'], dispatch)
        self.assertEqual(self.deliver(echo=True, mid='boundary', stamp=at + 120_000, text='my reply').status_code, 200)
        self.assertNotIn('dispatch', self.thread())

    def test_unknown_dispatch_requires_strictly_newer_inbound_position(self):
        dispatch = self.ambiguous_reply()
        for mid, stamp in [('Z', self.t1-1), ('T0', self.t1), ('T1', self.t1)]:
            self.assertEqual(self.deliver(mid=mid, stamp=stamp).status_code, 200)
            self.assertEqual(self.thread()['dispatch'], dispatch)
        self.assertEqual(self.deliver(mid='T2', stamp=self.t1).status_code, 200)
        self.assertNotIn('dispatch', self.thread())
        self.sender.assert_called_once()

    def test_unknown_dispatch_later_inbound_wins_even_with_smaller_mid(self):
        self.ambiguous_reply()
        self.assertEqual(self.deliver(mid='A', stamp=self.t1+1).status_code, 200)
        self.assertNotIn('dispatch', self.thread())
        self.sender.assert_called_once()

    def test_receipt_save_failure_replaces_live_nonce_with_unknown_dispatch(self):
        token = self.start_reply()
        with patch.object(si, 'save_message', side_effect=sqlite3.OperationalError('fixture')) as save:
            self.assertEqual(self.client.post(self.route + '/reply', json=token).status_code, 502)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[1]['message_id'], 'T3')
        nonce = si.digest(token['token'])
        thread = self.thread()
        self.assertEqual(thread['dispatch']['state'], 'unknown')
        self.assertEqual(thread['dispatch']['nonce'], nonce)
        self.assertNotIn('dispatch_started_at', thread)
        self.assertEqual(self.db.get('social-preview:' + nonce)['state'], 'unknown')
        self.assertEqual(self.client.post(self.route + '/reply', json=token).status_code, 409)
        self.sender.assert_called_once()

    def test_resolve_unknown_requires_reviewer_audits_and_invalidates_old_preview(self):
        dispatch = self.ambiguous_reply()
        route = self.route + '/resolve-dispatch'
        previous = self.client.get(self.route).json()['view_version']
        stale = self.preview_reply()
        with patch.dict(self.user, role='viewer'):
            self.assertEqual(self.client.post(route).status_code, 403)
        self.assertEqual(self.thread()['dispatch'], dispatch)
        self.assertFalse(any(r['kind'] == 'social-audit' for r in self.records()))

        result = self.client.post(route)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('dispatch', self.thread())
        current = self.client.get(self.route).json()['view_version']
        self.assertNotEqual(current, previous)
        self.assertEqual(result.json(), {'resolved': True, 'view_version': current})
        self.assertEqual(self.client.post(route).json(), {'resolved': False, 'view_version': current})
        audits = [r for r in self.records() if r['kind'] == 'social-audit']
        self.assertEqual([(a['action'], a['actor'], a['thread_id']) for a in audits],
                         [('resolve-dispatch', self.user['id'], self.tid)])
        self.assertEqual(self.client.post(self.route + '/reply', json=stale).status_code, 409)
        self.sender.assert_called_once()
        self.sender.side_effect = None
        sent = self.client.post(self.route + '/reply', json=self.preview_reply())
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'T3'})
        self.assertEqual(self.sender.call_count, 2)

    def test_resolve_refuses_live_dispatch_during_graph_send(self):
        token = self.start_reply()
        intent_key = 'social-preview:' + si.digest(token['token'])
        version = self.client.get(self.route).json()['view_version']

        def send(thread, text):
            self.clock.time.return_value += 59
            self.assertEqual(self.db.get(intent_key)['state'], 'dispatching')
            claimed = self.thread()
            self.assertTrue(claimed['dispatch'])
            result = self.client.post(self.route + '/resolve-dispatch')
            self.assertEqual(result.json(), {'resolved': False, 'view_version': version})
            self.assertEqual(self.thread(), claimed)
            self.assertEqual(self.db.get(intent_key)['state'], 'dispatching')
            self.assertFalse(any(r['kind'] == 'social-audit' for r in self.records()))
            return 'T3'

        self.sender.side_effect = send
        sent = self.client.post(self.route + '/reply', json=token)
        self.assertEqual(sent.json(), {'status': 'sent', 'message_id': 'T3'})
        self.assertNotIn('dispatch', self.thread())
        self.sender.assert_called_once()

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
