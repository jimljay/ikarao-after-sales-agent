import asyncio
import gc
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import main, zoom_phone_media as media
from app.operations import OperationsStore


class ZoomPhoneEvents(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        secret = Path(directory.name, 'token')
        self.key = b'fixture-key'
        secret.write_bytes(self.key + b'\n')
        environment = patch.dict(os.environ, {
            'ZOOM_PHONE_WEBHOOK_SECRET_FILE': str(secret), 'ZOOM_PHONE_ACCOUNT_ID': 'account',
            'ZOOM_PHONE_OWNER_TYPE': 'user', 'ZOOM_PHONE_OWNER_ID': 'target',
            'ZOOM_PHONE_EXTENSION':'802','ZOOM_PHONE_START_AT':'2026-12-15T00:00:00Z',
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.store = OperationsStore('sqlite', str(Path(directory.name, 'operations.db')))
        self.addCleanup(self.store.close)
        mock_store = patch.object(main, 'base_operations', return_value=self.store)
        mock_store.start()
        self.addCleanup(mock_store.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def post(self, event, payload, timestamp=None, key=None):
        raw = json.dumps({'event': event, 'payload': payload}).encode()
        stamp = str(timestamp or int(time.time()))
        sig = hmac.digest(key or self.key, b'v0:' + stamp.encode() + b':' + raw, 'sha256').hex()
        return self.client.post('/webhooks/zoom-phone', content=raw, headers={
            'x-zm-request-timestamp': stamp, 'x-zm-signature': 'v0=' + sig,
        })

    def notification(self, event='phone.recording_completed', account='account', **overrides):
        item = dict(date_time='2026-12-15T01:00:00Z',id='recording', call_id='call', direction='inbound', owner={'type':'user','id':'target'},
                    download_url='private fixture', caller_number='private fixture')
        return self.post(event, {'account_id':account, 'object':{'recordings':[dict(item, **overrides)]}})

    def rows(self):
        return [json.loads(r[0]) for r in self.store._conn.execute('SELECT data FROM operations')]

    def test_challenge_and_signature(self):
        event = 'endpoint.url_validation'
        payload = {'plainToken':'fixture'}
        response = self.post(event, payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'plainToken':'fixture', 'encryptedToken':hmac.new(self.key,b'fixture',hashlib.sha256).hexdigest()})
        self.assertEqual(self.post(event, payload, key=b'other-fixture').status_code, 401)
        self.assertEqual(self.post(event, payload, timestamp=int(time.time())-400).status_code, 401)
        with patch.dict(os.environ, ZOOM_PHONE_WEBHOOK_SECRET_FILE=''):
            self.assertEqual(self.post(event, payload).status_code, 503)
        self.assertEqual(self.rows(), [])

    def test_target_scope(self):
        self.assertEqual(self.notification(account='other').status_code, 403)
        for change in ({'date_time':'2020-01-01T00:00:00Z'},{'direction':'outbound'}, {'owner':None}, {'owner':{'id':'other','type':'user'}},
                       {'owner':{'id':'target','type':'callQueue'}}):
            self.assertEqual(self.notification(**change).status_code, 204)
        with patch.dict(os.environ, ZOOM_PHONE_OWNER_ID=''):
            self.assertEqual(self.notification().status_code, 503)
        self.assertEqual(self.rows(), [])

    def test_webhook_filters_recording_type_and_accepting_extension(self):
        for change in ({'recording_type': 'OnDemand'}, {'recording_type': ''}, {'recording_type': 1},
                       {'accepted_by': {'extension_number': 803}}, {'accepted_by': {'extension_number': None}},
                       {'accepted_by': '802'}, {'accepted_by': []}):
            with self.subTest(change=change):
                self.assertEqual(self.notification(**change).status_code, 204)
                self.assertEqual(self.rows(), [])
        self.assertEqual(self.notification(recording_type=None, accepted_by={'extension_number': 802},
                                           date_time='2026-12-15T00:00:00Z').status_code, 204)
        self.assertEqual(len(self.rows()), 1)

    def test_denied_webhook_does_not_create_unknown_recording(self):
        owner = {'type': 'user', 'id': 'target', 'has_access_permission': False}
        self.assertEqual(self.notification(owner=owner).status_code, 204)
        self.assertEqual(self.rows(), [])

    def test_denied_webhook_restricts_existing_recording_despite_call_id_conflict(self):
        owner = {'type': 'user', 'id': 'target', 'has_access_permission': True}
        self.assertEqual(self.notification(owner=owner).status_code, 204)
        original, = self.rows()
        self.assertFalse(original.get('restricted'))
        self.assertNotIn('revocation_seq', original)
        for seq in (1, 2):
            original['revocation_seq'] = seq
            response = self.notification('phone.recording_transcript_completed', call_id='other',
                                         owner=dict(owner, has_access_permission=False))
            self.assertEqual(response.status_code, 204)
            self.assertEqual(self.rows(), [{**original, 'restricted': True, 'owner_denied': True}])

    def test_soft_deleted_webhook_only_restricts_existing_record(self):
        owner = {'type': 'user', 'id': 'target', 'extension_number': 802, 'has_access_permission': True}
        self.assertEqual(self.notification(owner=owner, soft_deleted=True).status_code, 204)
        self.assertEqual(self.rows(), [])

        self.assertEqual(self.notification(owner=owner).status_code, 204)
        original, = self.rows()
        self.assertFalse(original.get('restricted'))
        self.assertNotIn('revocation_seq', original)
        for seq in (1, 2):
            original['revocation_seq'] = seq
            response = self.notification('phone.recording_transcript_completed', owner=owner, soft_deleted=True)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(self.rows(), [{**original, 'restricted': True, 'owner_denied': True}])

        self.assertEqual(self.notification(owner=owner).status_code, 204)
        self.assertEqual(self.rows(), [{**original, 'restricted': True, 'owner_denied': True}])

    def test_filtered_webhook_revocation_only_restricts_existing_record(self):
        owner = {'type': 'user', 'id': 'target', 'has_access_permission': True}
        for reason in ('denied', 'deleted'):
            for change in ({'accepted_by': {'extension_number': 803}}, {'recording_type': 'OnDemand'}):
                with self.subTest(reason=reason, change=change):
                    recording_id = reason + '-' + next(iter(change))
                    event = dict(change, id=recording_id, soft_deleted=reason == 'deleted',
                                 owner=dict(owner, has_access_permission=reason != 'denied'))
                    before = self.rows()
                    self.assertEqual(self.notification(**event).status_code, 204)
                    self.assertCountEqual(self.rows(), before)

                    self.assertEqual(self.notification(id=recording_id, owner=owner).status_code, 204)
                    original, = [r for r in self.rows() if r['recording_id'] == recording_id]
                    self.assertFalse(original.get('restricted'))
                    self.assertNotIn('revocation_seq', original)
                    for seq in (1, 2):
                        original['revocation_seq'] = seq
                        response = self.notification('phone.recording_transcript_completed', **event)
                        self.assertEqual(response.status_code, 204)
                        self.assertCountEqual(self.rows(), [*before, {**original, 'restricted': True, 'owner_denied': True}])

    def test_soft_deleted_webhook_still_validates_recording_and_call_ids(self):
        for change in ({'id': ''}, {'id': 1}, {'call_id': 1}):
            with self.subTest(change=change):
                self.assertEqual(self.notification(soft_deleted=True, **change).status_code, 400)
        self.assertEqual(self.rows(), [])

    def test_merge_and_minimum_fields(self):
        for event in ('phone.recording_transcript_completed','phone.recording_completed','phone.recording_completed'):
            self.assertEqual(self.notification(event).status_code, 204)
        self.assertEqual(self.notification(call_id='other').status_code, 409)
        record,=self.rows()
        self.assertTrue(record.pop('key').startswith('zoom_recording_'))
        self.assertEqual(record,dict(kind='zoom_recording',account_id='account',owner_type='user',caller_number='private fixture',date_time='2026-12-15T01:00:00Z',
                         owner_id='target',recording_id='recording',followup_group=['call','call'],call_id='call',audio_ready=True,transcript_ready=True))

    def test_record_target_and_reviewer_permissions(self):
        from app.zoom_phone import channel_status, authorized_record
        from fastapi import HTTPException
        actor={'id':'reviewer','role':'staff'}
        values={'ZOOM_PHONE_REVIEWER_IDS':'reviewer','ZOOM_PHONE_EXTENSION':'802'}
        with patch.dict(os.environ,values):
            self.notification(owner={'type':'user','id':'target','extension_number':800})
            self.assertEqual(channel_status(actor)['records'],[])
            self.notification(owner={'type':'user','id':'target','extension_number':802},
                              download_url='https://zoom.us/v2/phone/recording/download/audio-id')
            item,=channel_status(actor)['records']
            self.assertNotIn('audio_file',item)
            self.assertEqual(authorized_record(item['key'],actor)['audio_file'],'audio-id')
            for who in ({'id':'other','role':'staff'},{'id':'operator','role':'admin'}):
                with self.assertRaises(HTTPException): authorized_record(item['key'],who)
            self.notification(owner={'type':'user','id':'target','has_access_permission':False})
            self.assertFalse(channel_status(actor)['records'])
            with self.assertRaises(HTTPException): authorized_record(item['key'],actor)

    def configure_oauth(self):
        self.enterContext(patch.dict(os.environ, ZOOM_PHONE_CLIENT_ID='synthetic',
                                     ZOOM_PHONE_CLIENT_SECRET_FILE=os.environ['ZOOM_PHONE_WEBHOOK_SECRET_FILE']))
        self.enterContext(patch.object(media, '_cached', None))

    def test_oauth_rejects_encoding_before_read(self):
        self.configure_oauth()
        response = httpx.Response(200, headers={'content-encoding': 'gzip, gzip'}, content=iter([b'unread']))
        with httpx.MockTransport(lambda req: response) as transport, self.assertRaises(HTTPException) as error:
            media.token(transport)
        self.assertEqual((error.exception.status_code, error.exception.detail),
                         (502, 'Zoom 返回了不支持的内容编码。'))
        self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        self.assertIsNone(media._cached)

    def test_oauth_deadline_closes_stalled_body_and_unlocks(self):
        self.configure_oauth()
        self.enterContext(patch.object(media, 'OAUTH_DEADLINE', 0.1))
        closed = threading.Event()

        class StalledBody(httpx.SyncByteStream):
            def __iter__(self):
                yield b'{'
                if not closed.wait(1):
                    raise AssertionError('OAuth body was not closed')
                raise httpx.ReadError('closed')

            def close(self):
                closed.set()

        response = httpx.Response(200, stream=StalledBody())
        with httpx.MockTransport(lambda req: response) as transport, self.assertRaises(HTTPException) as error:
            media.token(transport)
        self.assertEqual(error.exception.status_code, 504)
        self.assertTrue(closed.is_set())
        self.assertFalse(media._token_lock.locked())
        self.assertIsNone(media._cached)

    def test_oauth_lock_wait_obeys_deadline(self):
        self.configure_oauth()
        lock = self.enterContext(patch.object(media, '_token_lock', threading.Lock()))
        self.enterContext(patch.object(media, 'OAUTH_DEADLINE', 0.05))
        lock.acquire()
        # Bound the test even if an unbounded lock wait is reintroduced.
        fallback = threading.Timer(1.0, lock.release)
        fallback.start()
        try:
            with httpx.MockTransport(lambda req: self.fail('unexpected OAuth request')) as transport:
                with self.assertRaises(HTTPException) as error:
                    media.token(transport)
            self.assertEqual((error.exception.status_code, error.exception.detail), (504, 'Zoom 媒体读取超时。'))
            self.assertTrue(lock.locked())
        finally:
            fallback.cancel()
            fallback.join()
            if lock.locked():
                lock.release()

    def test_stalled_oauth_and_audio_open_release_locks_before_late_response(self):
        self.configure_oauth()
        self.enterContext(patch.object(media, 'AUDIO_SETUP_DEADLINE', 0.1))
        slots = self.enterContext(patch.object(media, '_audio_slots', threading.BoundedSemaphore(1)))
        for method in ('POST', 'GET'):
            with self.subTest(method=method), patch.object(httpx, 'HTTPTransport') as factory:
                entered = threading.Event()
                release = threading.Event()
                cleaned = threading.Event()
                late = httpx.Response(200, stream=httpx.ByteStream(b'unread'))
                transport = factory.return_value

                def stalled(request):
                    if request.method != method:
                        data = dict(access_token='synthetic', scope=' '.join(media.SCOPE), expires_in=3600)
                        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(data).encode()))
                    entered.set()
                    release.wait(2)
                    return late

                def close():
                    if late.is_closed:
                        cleaned.set()

                transport.handle_request.side_effect = stalled
                transport.close.side_effect = close
                start = time.monotonic()
                try:
                    with self.assertRaises(HTTPException) as error:
                        media.get_media({'audio_file': 'file', 'confirmed_audio_file': 'file'}, 'audio')
                    elapsed = time.monotonic() - start
                    self.assertEqual((error.exception.status_code, error.exception.detail),
                                     (504, 'Zoom 媒体读取超时。'))
                    self.assertGreaterEqual(elapsed, 0.09)
                    self.assertLess(elapsed, 1)
                    self.assertTrue(entered.is_set())
                    transport.close.assert_called()
                    self.assertFalse(media._token_lock.locked())
                    self.assertTrue(slots.acquire(blocking=False))
                    slots.release()
                    self.assertFalse(late.is_closed)
                finally:
                    release.set()
                self.assertTrue(cleaned.wait(1))
                self.assertTrue(late.is_closed)
                self.assertFalse(late.is_stream_consumed)

    def test_stalled_request_holds_worker_slot_until_it_exits(self):
        workers = self.enterContext(patch.object(media, '_media_workers', threading.BoundedSemaphore(1)))
        entered = threading.Event()
        release = threading.Event()
        late = httpx.Response(200, stream=httpx.ByteStream(b'late'))

        def handle_request(request):
            if not entered.is_set():
                entered.set()
                release.wait(2)
                return late
            return httpx.Response(200, content=b'retry')

        def read(timeout):
            return media.request(transport, 'GET', 'https://example.test/', {},
                                 deadline=time.monotonic() + timeout)

        with httpx.MockTransport(handle_request) as transport:
            try:
                start = time.monotonic()
                with self.assertRaises(HTTPException) as error:
                    read(0.1)
                elapsed = time.monotonic() - start
                self.assertEqual(error.exception.status_code, 504)
                self.assertGreaterEqual(elapsed, 0.09)
                self.assertLess(elapsed, 1)
                self.assertTrue(entered.is_set())
                with self.assertRaises(HTTPException) as error:
                    read(0.5)
                self.assertEqual((error.exception.status_code, error.exception.detail),
                                 (503, 'Zoom 媒体读取繁忙，请稍后重试。'))
                self.assertFalse(late.is_closed)
            finally:
                release.set()
            self.assertTrue(workers.acquire(timeout=1))
            workers.release()
            self.assertTrue(late.is_closed)
            self.assertEqual(read(1).content, b'retry')

    def test_request_timeout_budget_and_original_errors(self):
        with patch.object(media, 'time') as clock, patch.object(httpx, 'HTTPTransport') as factory:
            clock.monotonic.return_value = 100.0
            transport = factory.return_value
            for failure in (HTTPException(403), httpx.ConnectError('failed')):
                with self.subTest(failure=type(failure)):
                    transport.handle_request.side_effect = failure
                    with self.assertRaises(type(failure)) as error:
                        media.request(transport, 'GET', 'https://example.test/', {}, deadline=120.0)
                    self.assertIs(error.exception, failure)
                    request, = transport.handle_request.call_args.args
                    self.assertEqual(request.extensions['timeout'],
                                     dict(read=12.0, connect=5.0, write=12.0, pool=20.0))
            transport.close.assert_not_called()

    def test_media_uses_fresh_target_and_zoom_only(self):
        import httpx
        from app import zoom_phone_media as media
        from fastapi import HTTPException
        calls=[]
        def streamed_json(data):
            return httpx.Response(200, stream=httpx.ByteStream(json.dumps(data).encode()))

        def transport(request):
            self.assertEqual(request.headers['accept-encoding'], 'identity')
            calls.append((request.url.host,request.url.path,'authorization' in request.headers))
            if request.url.host=='zoom.us':
                return streamed_json({'access_token':'synthetic','scope':' '.join(media.SCOPE),'expires_in':3600})
            if request.url.host=='api.zoom.us':
                return httpx.Response(302,headers={'location':'https://example.zoom.us/transcript/content'})
            return streamed_json({'segments':[{'text':'Synthetic transcript.'}]})
        with patch.object(httpx,'HTTPTransport',side_effect=lambda **kw:httpx.MockTransport(transport)):
            for _ in range(2):
                result=media.get_media({'transcript_file':'example-id'},'transcript',member_token='member-fixture')
                self.assertEqual(result['text'],'Synthetic transcript.')
        self.assertEqual(calls.count(('zoom.us','/oauth/token',True)),0)
        self.assertEqual(calls.count(('example.zoom.us','/transcript/content',False)),2)
        self.assertIsNone(media.media_id('https://example.org/recording/download/audio','audio'))


class ZoomMediaLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(media, 'time')).monotonic
        self.clock.return_value = 100.0
        self.factory = self.enterContext(patch.object(httpx, 'HTTPTransport'))
        self.transport = self.factory.return_value
        self.token = self.enterContext(patch.object(media, 'token', return_value='synthetic'))
        self.enterContext(patch.object(media, '_inflight_text', {}))
        self.enterContext(patch.object(media, '_audio_slots', threading.BoundedSemaphore(1)))

    def test_transcript_deadline_spans_redirect_and_body_then_allows_retry(self):
        def slow_body():
            yield b'{"text":'
            self.clock.return_value = 131.0
            yield b'"late"}'

        late = httpx.Response(200, content=slow_body())

        def download(request):
            if request.url.host == 'api.zoom.us':
                self.clock.return_value = 128.0
                return httpx.Response(302, headers={'location': 'https://example.zoom.us/content'})
            timeout = request.extensions['timeout']
            self.assertEqual((timeout['read'], timeout['connect']), (2.0, 2.0))
            return late

        self.transport.handle_request.side_effect = download
        with self.assertRaises(HTTPException) as error:
            media.member_transcript('file', None, 'member-fixture')
        self.assertEqual((error.exception.status_code, error.exception.detail), (504, 'Zoom 媒体读取超时。'))
        self.token.assert_not_called()
        self.assertTrue(late.is_closed)
        self.transport.close.assert_called_once_with()
        self.assertEqual(media._inflight_text, {})

        def retry(request):
            self.clock.return_value = 150.0
            return httpx.Response(200, stream=httpx.ByteStream(b'{"text":"ready"}'))

        self.transport.handle_request.side_effect = retry
        self.assertEqual(media.member_transcript('file', None, 'member-fixture')['text'], 'ready')
        self.clock.return_value = 161.0
        self.assertEqual(media.member_transcript('file', None, 'member-fixture')['text'], 'ready')
        self.assertEqual(self.factory.call_count, 3)

    def audio(self):
        return media.get_media({'audio_file': 'file', 'confirmed_audio_file': 'file'}, 'audio')

    def assert_slot_free(self):
        self.assertTrue(media._audio_slots.acquire(blocking=False))
        media._audio_slots.release()

    def test_media_rejects_encoding_before_read(self):
        for kind in ('audio', 'transcript'):
            with self.subTest(kind=kind):
                response = httpx.Response(200, headers={'content-encoding': 'gzip, gzip',
                                                        'content-type': 'audio/mpeg'}, content=iter([b'unread']))
                self.transport.handle_request.return_value = response
                with self.assertRaises(HTTPException) as error:
                    media.get_media({kind + '_file': 'file'}, kind, member_token='member-fixture')
                self.assertEqual((error.exception.status_code, error.exception.detail),
                                 (502, 'Zoom 返回了不支持的内容编码。'))
                self.assertFalse(response.is_stream_consumed)
                self.assertTrue(response.is_closed)
                self.assert_slot_free()

    def test_identity_tokens_allow_raw_bytes(self):
        response = httpx.Response(200, headers={'content-encoding': ' Identity, , IDENTITY '},
                                  content=iter([b'ab', b'c']))
        with patch.object(response, 'iter_bytes', side_effect=AssertionError('decoded read')):
            self.assertEqual(media.limited(response, 3), b'abc')

    def test_audio_header_deadline_closes_transport_and_overrides_late_errors(self):
        self.enterContext(patch.object(media, 'AUDIO_SETUP_DEADLINE', 0.03))
        closed = threading.Event()
        self.transport.close.side_effect = closed.set

        def slow_headers(request):
            self.assertTrue(closed.wait(1))
            raise failure

        self.transport.handle_request.side_effect = slow_headers
        for failure in (httpx.ReadError('closed'), ValueError('closed'), RuntimeError('closed')):
            with self.subTest(failure=type(failure)):
                closed.clear()
                self.transport.close.reset_mock()
                with self.assertRaises(HTTPException) as error:
                    self.audio()
                self.assertEqual((error.exception.status_code, error.exception.detail), (504, 'Zoom 媒体读取超时。'))
                self.transport.close.assert_called_once_with()
                self.assert_slot_free()

    def test_transcript_deadline_interrupts_stalled_body(self):
        self.enterContext(patch.object(media, 'TRANSCRIPT_DEADLINE', 0.05))
        closed = threading.Event()
        self.transport.close.side_effect = closed.set

        def stalled_body():
            yield b'{"text":'
            self.assertTrue(closed.wait(1))
            yield b'"late"}'

        response = httpx.Response(200, content=stalled_body())
        self.transport.handle_request.return_value = response
        with self.assertRaises(HTTPException) as error:
            media.get_media({'transcript_file': 'file'}, 'transcript', member_token='member-fixture')
        self.assertEqual((error.exception.status_code, error.exception.detail), (504, 'Zoom 媒体读取超时。'))
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()

    def open_audio(self):
        response = httpx.Response(200, headers={'content-type': 'audio/mpeg'}, content=iter([b'abc']))
        self.transport.handle_request.return_value = response
        stream = self.audio()
        self.assertFalse(media._audio_slots.acquire(blocking=False))
        return response, stream

    async def receive(self):
        await asyncio.Event().wait()

    async def test_audio_start_abort_releases_slot_before_iteration(self):
        response, stream = self.open_audio()
        failure = RuntimeError('disconnected')

        async def send(message):
            self.assertEqual(message['type'], 'http.response.start')
            raise failure

        with self.assertRaises((RuntimeError, ExceptionGroup)) as error:
            await stream({'type': 'http'}, self.receive, send)
        caught = error.exception
        if isinstance(caught, ExceptionGroup):
            caught, = caught.exceptions
        self.assertIs(caught, failure)
        self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    def test_discarded_audio_releases_slot_without_iteration(self):
        response, stream = self.open_audio()
        ref = weakref.ref(stream)
        del stream
        gc.collect()
        self.assertIsNone(ref())
        self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    async def test_audio_deadline_cancels_stalled_send(self):
        self.enterContext(patch.object(media, 'AUDIO_STREAM_DEADLINE', 0.1))
        response, stream = self.open_audio()
        cancelled = asyncio.Event()

        async def send(message):
            if message['type'] == 'http.response.body':
                self.assertEqual(message['body'], b'abc')
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        await asyncio.wait_for(stream({'type': 'http'}, self.receive, send), timeout=2)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    async def test_audio_delayed_dispatch_only_waits_for_remaining_budget(self):
        response, stream = self.open_audio()
        self.clock.return_value += media.AUDIO_STREAM_DEADLINE - 0.1
        started = asyncio.Event()

        async def send(message):
            self.assertEqual(message['type'], 'http.response.start')
            started.set()
            await asyncio.Event().wait()

        await asyncio.wait_for(stream({'type': 'http'}, self.receive, send), timeout=2)
        self.assertTrue(started.is_set())
        self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    async def test_audio_expired_before_dispatch_returns_504_without_starting(self):
        response, stream = self.open_audio()
        self.clock.return_value += media.AUDIO_STREAM_DEADLINE

        async def send(message):
            self.fail('expired audio must not start streaming')

        with self.assertRaises(HTTPException) as error:
            await stream({'type': 'http'}, self.receive, send)
        self.assertEqual(error.exception.status_code, 504)
        self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    async def test_audio_timer_releases_slot_without_asgi_or_gc(self):
        self.enterContext(patch.object(media, 'AUDIO_STREAM_DEADLINE', 0.05))
        response, stream = self.open_audio()
        self.assertTrue(await asyncio.to_thread(media._audio_slots.acquire, timeout=1))
        media._audio_slots.release()
        self.assertTrue(response.is_closed)
        await stream.background()
        self.transport.close.assert_called_once_with()

    def test_audio_oversized_header_rejected_before_streaming(self):
        response = httpx.Response(200, headers={'content-type': 'audio/mpeg',
                                               'content-length': str(media.AUDIO_MAX_BYTES + 1)},
                                  content=iter([b'a']))
        self.transport.handle_request.return_value = response
        with self.assertRaises(HTTPException) as error:
            self.audio()
        self.assertEqual((error.exception.status_code, error.exception.detail),
                         (502, 'Zoom 返回的内容超过了读取上限。'))
        self.assertTrue(response.is_closed)
        self.assertFalse(response.is_stream_consumed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()

    async def test_audio_content_length_validation_and_exact_limit(self):
        self.enterContext(patch.object(media, 'AUDIO_MAX_BYTES', 3))
        for length in ('-1', '+3', '3.0', ' 3', '3, 3', '３', '003'):
            with self.subTest(length=length):
                headers = {b'content-type': b'audio/mpeg', b'content-length': length.encode()}
                self.transport.handle_request.return_value = httpx.Response(200, headers=headers, content=iter([b'abc']))
                stream = self.audio()
                self.assertEqual(stream.headers.get('content-length'), '003' if length == '003' else None)
                self.assertEqual([part async for part in stream.body_iterator], [b'abc'])
                await stream.background()
                self.assert_slot_free()

    async def check_aborted_stream(self, pieces):
        response = httpx.Response(200, headers={'content-type': 'audio/mpeg'}, content=pieces)
        self.transport.handle_request.return_value = response
        stream = self.audio()
        self.assertEqual(await anext(stream.body_iterator), b'abc')
        with self.assertRaisesRegex(RuntimeError, '^Zoom audio stream limit exceeded$'):
            await anext(stream.body_iterator)
        self.assertTrue(response.is_closed)
        self.transport.close.assert_called_once_with()
        self.assert_slot_free()
        await stream.background()
        self.transport.close.assert_called_once_with()

    async def test_audio_stream_aborts_before_overflow_chunk(self):
        self.enterContext(patch.object(media, 'AUDIO_MAX_BYTES', 4))
        await self.check_aborted_stream(iter([b'abc', b'de']))

    async def test_audio_stream_aborts_on_late_chunk(self):
        def delayed():
            yield b'abc'
            self.clock.return_value += media.AUDIO_STREAM_DEADLINE + 1
            yield b'd'

        await self.check_aborted_stream(delayed())

    async def test_audio_concurrency_rejects_before_transport_and_recovers(self):
        self.enterContext(patch.object(media, '_audio_slots', threading.BoundedSemaphore(media.AUDIO_MAX_CONCURRENT)))
        self.transport.handle_request.side_effect = lambda req: httpx.Response(
            200, headers={'content-type': 'audio/mpeg'}, content=b'abc')
        streams = [self.audio() for _ in range(media.AUDIO_MAX_CONCURRENT)]
        with self.assertRaises(HTTPException) as error:
            self.audio()
        self.assertEqual((error.exception.status_code, error.exception.detail), (503, '录音读取繁忙，请稍后重试。'))
        self.assertEqual(self.factory.call_count, media.AUDIO_MAX_CONCURRENT)
        await streams.pop().background()
        streams.append(self.audio())
        for stream in streams:
            await stream.background()

    def test_audio_setup_timeout_and_transport_failure_release_slot(self):
        for failure, status in ((httpx.ReadTimeout('timeout'), 504), (httpx.ReadError('error'), 502)):
            with self.subTest(status=status):
                self.transport.handle_request.side_effect = failure
                with self.assertRaises(HTTPException) as error:
                    self.audio()
                self.assertEqual(error.exception.status_code, status)
                self.assert_slot_free()
        self.token.assert_called_with(self.transport, deadline=120.0)
        self.assertEqual(self.transport.close.call_count, 2)
