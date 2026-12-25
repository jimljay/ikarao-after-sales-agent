import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from datetime import datetime,timezone
from unittest.mock import MagicMock, Mock, patch
import httpx
from app.operations import OperationsStore
from app import zoom_phone
from app import zoom_user_history as h


def stream_response(status, data):
    # json= and content= eagerly consume the response before iter_raw() can run.
    payload = data if isinstance(data, bytes) else json.dumps(data).encode()
    return httpx.Response(status, stream=httpx.ByteStream(payload))


class UserHistoryTests(unittest.TestCase):
    target=('account','user','owner802')
    now=datetime(2026,12,17,6,5,tzinfo=timezone.utc).timestamp()
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store=OperationsStore('sqlite',str(Path(temp.name)/'test.sqlite3'))
    def row(self,i,day=17,**updates):
        return dict(dict(direction='inbound',callee_ext_number=802,callee_ext_type='user',callee_email='cs@ikarao.com',
                    call_element_id=f'elt{day}-{i}',call_id=f'call{day}-{i}',recording_id='',start_time=f'2026-12-{day}T00:{i:02}:00Z',
                    result='no_answer',caller_did_number='1000'),**updates)
    def test_normal_entry_and_two_days(self):
        first=[self.row(i,16,result='answered' if i<4 else ('abandoned' if i>=18 else 'no_answer'),recording_id=f'R16-{i}' if i<4 else '') for i in range(20)]
        second=[self.row(i,result='answered' if i<9 else ('abandoned' if i==14 else 'no_answer'),recording_id=f'R17-{i}' if i<9 else '') for i in range(15)]
        media=[]
        for row in first[:4]+second[:9]:
            rid=row['recording_id']
            k='zoom_recording_'+('a' if rid.startswith('R16') else 'b')*62+rid.split('-')[1].zfill(2)
            rec=dict(key=k,kind='zoom_recording',account_id='account',owner_type='user',owner_id='owner802',
                     recording_id=rid,call_id=row['call_id'],date_time=row['start_time'],restricted=rid not in ('R16-0','R16-1','R16-2'),audio_ready=True)
            self.store._atomic(k,lambda old:(rec,None));media.append(rec)
        def fetch(url,params):
            self.assertEqual(url,'https://api.zoom.us/v2/phone/users/me/call_history')
            self.assertEqual(params['directions'],'inbound')
            if params.get('next_page_token')=='next':
                return dict(call_elements=second+[second[0],self.row(30,direction='outbound'),self.row(31,callee_ext_number=803),self.row(32,callee_email='other@example.test')])
            return dict(call_elements=first,next_page_token='next')
        self.assertEqual(h.reconcile(fetch,self.store,self.target,self.now),35)
        self.assertEqual(h.reconcile(fetch,self.store,self.target,self.now+120),0)
        with patch('app.main.base_operations',return_value=self.store),patch.object(zoom_phone,'channel_target',return_value=self.target),patch.dict('os.environ',ZOOM_PHONE_REVIEWER_IDS='staff802'),patch('app.zoom_user_history.time.time',return_value=self.now+120):
            records=zoom_phone.channel_status({'id':'staff802','role':'staff'})['records']
            self.assertEqual(len(records),35)
            self.assertEqual(sum(bool(r.get('audio_ready')) for r in records),0)
            self.assertEqual(sum(r.get('member_key') is not None for r in records),3)
            self.assertEqual(sum(r.get('media_state')=='录音受限' for r in records),10)
            self.assertEqual(sum(r.get('media_state')=='无可用录音' for r in records),22)
            with self.assertRaisesRegex(Exception,'403'):
                zoom_phone.channel_status({'id':'else','role':'staff'})
            for rec in records:
                if rec.get('metadata_only'):
                    with self.assertRaisesRegex(Exception,'404'):
                        zoom_phone.authorized_record(rec['key'],{'id':'staff802','role':'staff'})
    def test_partial_scan_preserves_last_good_then_expires(self):
        h.reconcile(lambda *a:dict(call_elements=[self.row(0)]),self.store,self.target,self.now)
        def bad(url,params):return dict(call_elements=[self.row(1)],next_page_token='repeat')
        with self.assertRaisesRegex(ValueError,'repeated'):
            h.reconcile(bad,self.store,self.target,self.now+120)
        saved=self.store.get(h.key(self.target))
        self.assertEqual(len(h.merge(saved,[],(),self.now+120)),1)
        self.assertEqual(h.merge(saved,[],(),self.now+601),[])
    def test_hidden_caller_and_distinct_identical_calls(self):
        rows=[self.row(0,hide_caller_id=True),self.row(1,hide_caller_id=True)]
        h.reconcile(lambda *a:dict(call_elements=rows),self.store,self.target,self.now)
        result=h.merge(self.store.get(h.key(self.target)),[],(),self.now)
        self.assertEqual(len(result),2);self.assertEqual({r['caller_number'] for r in result},{''})

    def test_refresh_scope_binding_rotation_and_revocation(self):
        import base64
        from scripts.sync_zoom_user_history import run
        path=Path(tempfile.mkdtemp())/'grant.json'
        self.addCleanup(lambda:(path.unlink(missing_ok=True),path.parent.rmdir()))
        path.write_text(json.dumps(dict(scope=h.SCOPE,owner='owner802',client_id='public',refresh_token='fixture1')))
        segment=base64.urlsafe_b64encode(b'{"uid":"owner802"}').decode().rstrip('=')
        forbidden=False
        def send(req):
            if req.url.host=='zoom.us':
                self.assertIn(b'grant_type=refresh_token',req.content)
                return stream_response(200,dict(scope=h.SCOPE,access_token='x.'+segment+'.x',refresh_token='fixture2',expires_in=3600))
            self.assertEqual(req.url.path,'/v2/phone/users/me/call_history')
            return stream_response(403 if forbidden else 200,dict(call_elements=[self.row(2)]))
        with httpx.Client(transport=httpx.MockTransport(send)) as client,patch.dict('os.environ',ZOOM_PHONE_EXTENSION='802'):
            self.assertEqual(run(client,self.store,self.target,path,self.now),1)
            self.assertEqual(json.loads(path.read_text())['refresh_token'],'fixture2')
            forbidden=True
            with self.assertRaises(httpx.HTTPStatusError):
                run(client,self.store,self.target,path,self.now+120)
            self.assertEqual(h.merge(self.store.get(h.key(self.target)),[],(),self.now+121),[])
            self.assertNotIn('access_token',json.loads(path.read_text()))
    def test_scope_mismatch_makes_zero_requests(self):
        from scripts.sync_zoom_user_history import run
        with tempfile.TemporaryDirectory() as directory,patch.dict('os.environ',ZOOM_PHONE_EXTENSION='802'):
            path=Path(directory)/'grant.json'
            path.write_text(json.dumps({'owner':'owner802','scope':h.SCOPE+':admin'}))
            client=Mock()
            with self.assertRaisesRegex(ValueError,'incorrect grant'):
                run(client,self.store,self.target,path,self.now)
            self.assertEqual(client.mock_calls,[])

    def test_transfer_legs_count_once_and_keep_answer(self):
        first=self.row(0,call_history_uuid='one-session')
        second=self.row(1,call_history_uuid='one-session',result='answered',recording_id='one-recording')
        for page in ([first,second],[second,first]):
            h.reconcile(lambda *a:dict(call_elements=page),self.store,self.target,self.now)
            items=self.store.get(h.key(self.target))['rows']
            self.assertEqual(len(items),1)
            self.assertEqual((items[0]['date_time'],items[0]['recording_id'],items[0]['result']),(first['start_time'],'one-recording','已接'))

    def test_worker_receives_only_802_and_clears_denied_snapshot(self):
        from scripts.sync_zoom_user_history import read_once
        def serve(request):
            self.assertEqual(request.url.path, '/v2/phone/users/me/call_history')
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            return stream_response(200,{'call_elements':[self.row(1,callee_user_id='owner802'),self.row(2,callee_user_id='else')]})
        with patch.dict('os.environ',ZOOM_PHONE_EXTENSION='802'), httpx.Client(transport=httpx.MockTransport(serve)) as client:
            self.assertEqual(read_once(client,self.store,self.target,'synthetic','owner802',self.now),1)
            with self.assertRaises(ValueError):
                read_once(client,self.store,self.target,'synthetic','other',self.now+1)
            self.assertEqual(read_once(client,self.store,self.target,'','owner802',self.now+2),0)
            self.assertEqual(self.store.get(h.key(self.target))['rows'],[])

    def test_oversized_oauth_preserves_snapshot_and_grant(self):
        from scripts.sync_zoom_user_history import run

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))
        grant = json.dumps(dict(scope=h.SCOPE, owner='owner802', client_id='public', refresh_token='fixture'))

        def serve(request):
            self.assertEqual(request.url.host, 'zoom.us')
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            return stream_response(200, b'{}'.ljust(64 * 1024 + 1))

        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', ZOOM_PHONE_EXTENSION='802'):
            path = Path(directory) / 'grant.json'
            path.write_text(grant)
            with httpx.Client(transport=httpx.MockTransport(serve)) as client:
                with self.assertRaisesRegex(ValueError, 'too large'):
                    run(client, self.store, self.target, path, self.now + 120)
            self.assertEqual(path.read_text(), grant)
            self.assertEqual(self.store.get(h.key(self.target)), saved)

    def test_oversized_second_history_page_preserves_snapshot(self):
        from scripts.sync_zoom_user_history import read_once, run

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))

        def serve(request):
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            if request.url.params.get('next_page_token') == 'next':
                return stream_response(200, b'{"call_elements":[]}'.ljust(2 * 1024 * 1024 + 1))
            return stream_response(200, dict(call_elements=[self.row(1)], next_page_token='next'))

        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', ZOOM_PHONE_EXTENSION='802'):
            path = Path(directory) / 'grant.json'
            path.write_text(json.dumps(dict(scope=h.SCOPE, owner='owner802', access_token='synthetic',
                                            expires=self.now + 3600)))
            with httpx.Client(transport=httpx.MockTransport(serve)) as client:
                for sync, args in ((run, (path,)), (read_once, ('synthetic', 'owner802'))):
                    with self.subTest(sync=sync.__name__):
                        with self.assertRaisesRegex(ValueError, 'too large'):
                            sync(client, self.store, self.target, *args, self.now + 120)
                        self.assertEqual(self.store.get(h.key(self.target)), saved)

    def test_encoded_history_preserves_snapshot(self):
        from scripts.sync_zoom_user_history import read_once

        class Unreadable(httpx.SyncByteStream):
            def __iter__(self):
                raise AssertionError('encoded body read')

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))
        for encoding in ('gzip', 'gzip, gzip', 'identity, GZip'):
            def serve(request):
                return httpx.Response(200, headers={'Content-Encoding': encoding}, stream=Unreadable())

            with self.subTest(encoding=encoding), patch.dict('os.environ', ZOOM_PHONE_EXTENSION='802'), \
                    httpx.Client(transport=httpx.MockTransport(serve)) as client:
                with self.assertRaisesRegex(ValueError, 'unexpected content encoding'):
                    read_once(client, self.store, self.target, 'synthetic', 'owner802', self.now + 120)
                self.assertEqual(self.store.get(h.key(self.target)), saved)

    def test_encoded_host_oauth_preserves_grant_and_snapshot(self):
        from io import BytesIO
        from scripts import sync_history_host as host

        grant = json.dumps(dict(scope=h.SCOPE, confidential=True, owner='owner802',
                                client_id='fixture', refresh_token='fixture'))
        for encoding in ('gzip', 'gzip, gzip', 'identity, GZip'):
            response = BytesIO(b'{}')
            response.headers = {'Content-Encoding': encoding}
            with self.subTest(encoding=encoding), patch.object(host, 'DIR') as directory, \
                    patch.object(host, 'build_opener') as opener, patch.object(host, 'save') as save, \
                    patch.object(host, 'sync') as sync, patch.object(response, 'read1', return_value=b'') as read:
                directory.__truediv__.return_value.read_text.side_effect = [grant, 'synthetic']
                opener.return_value.open.return_value = response
                with self.assertRaisesRegex(ValueError, 'unexpected content encoding'):
                    host.run()
                read.assert_not_called()
                save.assert_not_called()
                sync.assert_not_called()

    def test_history_stream_deadline(self):
        from scripts import sync_zoom_user_history as worker

        class Drip(httpx.SyncByteStream):
            def __iter__(self):
                yield b'{'
                raise AssertionError('waited for another chunk after deadline')

        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Drip()))
        with httpx.Client(transport=transport) as client, patch.object(worker, 'time') as clock:
            clock.monotonic.side_effect = [0.0, 0.0, 0.0, 20.1]
            with self.assertRaises(TimeoutError):
                worker._read_json_stream(client, 'GET', 'https://example.test/', maximum=2)

    def test_history_timer_interrupts_stalled_chunk(self):
        from scripts.sync_zoom_user_history import _read_json_stream

        closed = threading.Event()

        class SlowStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'{'
                if closed.wait(2):
                    raise httpx.ReadError('stream closed')
                yield b'}'

            def close(self):
                closed.set()

        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=SlowStream()))
        transport_closed = threading.Event()
        with httpx.Client(transport=transport) as client, patch.object(transport, 'close', transport_closed.set):
            start = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, 'Zoom response deadline exceeded'):
                _read_json_stream(client, 'GET', 'https://example.test/', maximum=2, deadline_seconds=0.1)
            self.assertLess(time.monotonic() - start, 1)
            self.assertTrue(transport_closed.wait(1))

    def test_history_open_deadline_exits_late_stream_and_preserves_snapshot(self):
        from functools import partial
        from scripts import sync_zoom_user_history as worker

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))
        entered = threading.Event()
        release = threading.Event()
        cleaned = threading.Event()
        client = MagicMock()
        cm = client.stream.return_value
        late = stream_response(403, {})

        def stalled():
            entered.set()
            release.wait(2)
            return late

        def close():
            if late.is_closed:
                cleaned.set()

        cm.__enter__.side_effect = stalled
        cm.__exit__.side_effect = lambda *args: late.close()
        client._transport.close.side_effect = close
        read = partial(worker._read_json_stream, deadline_seconds=0.1)
        with patch.dict('os.environ', ZOOM_PHONE_EXTENSION='802'), patch.object(worker, '_read_json_stream', read):
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(TimeoutError, 'Zoom response deadline exceeded'):
                    worker.read_once(client, self.store, self.target, 'synthetic', 'owner802', self.now + 120)
                elapsed = time.monotonic() - start
                self.assertGreaterEqual(elapsed, 0.09)
                self.assertLess(elapsed, 1)
                self.assertTrue(entered.is_set())
                client._transport.close.assert_called()
                cm.__exit__.assert_not_called()
                self.assertEqual(self.store.get(h.key(self.target)), saved)
            finally:
                release.set()
            self.assertTrue(cleaned.wait(1))
            cm.__exit__.assert_called_once_with(None, None, None)
            self.assertTrue(late.is_closed)
            self.assertEqual(self.store.get(h.key(self.target)), saved)

    def test_host_oauth_fixed_length_eof_closes_socket(self):
        import socket
        from http.client import HTTPResponse
        from scripts.sync_history_host import _read_limited_json

        client, server = socket.socketpair()
        with client, server:
            server.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
            with HTTPResponse(client) as response:
                response.begin()
                client.close()  # urllib leaves the response file as the last socket owner.
                self.assertEqual(_read_limited_json(response), {})
                self.assertTrue(response.isclosed())
                self.assertEqual(client.fileno(), -1)

    def test_host_oauth_checks_all_encoding_headers(self):
        from http.client import HTTPMessage
        from io import BytesIO
        from scripts.sync_history_host import _read_limited_json

        with BytesIO(b'{}') as response:
            response.headers = HTTPMessage()
            response.headers['Content-Encoding'] = 'identity'
            response.headers['Content-Encoding'] = 'gzip'
            with self.assertRaisesRegex(ValueError, 'unexpected content encoding'):
                _read_limited_json(response)
            self.assertEqual(response.tell(), 0)

    def host_refresh(self):
        from itertools import cycle
        from scripts import sync_history_host as host

        grant = json.dumps(dict(scope=h.SCOPE, confidential=True, owner='owner802',
                                client_id='fixture', refresh_token='fixture'))
        directory = self.enterContext(patch.object(host, 'DIR'))
        directory.__truediv__.return_value.read_text.side_effect = cycle([grant, 'synthetic'])
        opener = self.enterContext(patch.object(host, 'build_opener')).return_value
        sync = self.enterContext(patch.object(host, 'sync'))
        save = self.enterContext(patch.object(host, 'save'))
        return host, opener, sync, save

    def test_host_open_deadline_closes_late_response(self):
        from io import BytesIO

        host, opener, sync, save = self.host_refresh()
        release = threading.Event()
        closed = threading.Event()
        response = BytesIO(b'{}')
        self.enterContext(patch.object(response, 'close', side_effect=closed.set))

        def stalled_open(req, timeout):
            release.wait(2)
            return response

        opener.open.side_effect = stalled_open
        with patch.object(host, 'OAUTH_DEADLINE', 0.1):
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(TimeoutError, 'OAuth response deadline exceeded'):
                    host.run()
                self.assertLess(time.monotonic() - start, 1)
                opener.open.assert_called_once()
            finally:
                release.set()
        self.assertTrue(closed.wait(1))
        sync.assert_not_called()
        save.assert_not_called()

    def test_host_open_propagates_grant_denial_and_clears_snapshot(self):
        host, opener, sync, save = self.host_refresh()
        for code in (400, 401, 403):
            with self.subTest(code=code):
                error = host.HTTPError('https://example.test/', code, 'denied', {}, None)
                opener.open.side_effect = error
                with self.assertRaises(host.HTTPError) as caught:
                    host.run()
                self.assertIs(caught.exception, error)
                sync.assert_called_once_with('owner802', '')
                save.assert_not_called()
                sync.reset_mock()

    def test_host_oauth_size_limit(self):
        from io import BytesIO
        from scripts.sync_history_host import _read_limited_json

        payload = b'{}'.ljust(64 * 1024)
        self.assertEqual(_read_limited_json(BytesIO(payload)), {})
        response = BytesIO(payload + b'  ')
        with self.assertRaisesRegex(ValueError, 'too large'):
            _read_limited_json(response)
        self.assertEqual(response.tell(), len(payload) + 1)

    def test_host_oauth_deadline(self):
        from io import BytesIO
        from scripts import sync_history_host as host

        with patch.object(host, 'time') as clock:
            clock.monotonic.side_effect = [0.0, 0.0, 20.1]
            with self.assertRaises(TimeoutError):
                host._read_limited_json(BytesIO(b'{}'))

    def test_host_timer_interrupts_stalled_read1(self):
        from scripts.sync_history_host import _read_limited_json

        closed = threading.Event()
        response = Mock()
        response.headers = {'Content-Encoding': ' Identity , , IDENTITY '}
        response.close.side_effect = closed.set

        def drip(size):
            if response.read1.call_count == 1:
                return b'{'
            if closed.wait(2):
                raise OSError('stream closed')
            return b'}'

        response.read1.side_effect = drip
        response.read.side_effect = AssertionError('buffered read')
        start = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, 'OAuth response deadline exceeded'):
            _read_limited_json(response, deadline_seconds=0.1)
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(response.read1.call_count, 2)
        self.assertEqual(response.fp.raw._sock.settimeout.call_count, 2)

    def test_host_open_consumes_oauth_deadline(self):
        from io import BytesIO
        from scripts import sync_history_host as host

        grant = json.dumps(dict(scope=h.SCOPE, confidential=True, owner='owner802',
                                client_id='fixture', refresh_token='fixture'))
        response = BytesIO(b'{}')
        with patch.object(host, 'DIR') as directory, patch.object(host, 'build_opener') as opener, \
                patch.object(host, 'time') as clock, patch.object(response, 'read1', return_value=b'') as read:
            directory.__truediv__.return_value.read_text.side_effect = [grant, 'synthetic']
            clock.monotonic.side_effect = [0.0, 0.0, host.OAUTH_DEADLINE + 0.1]
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(TimeoutError, 'OAuth response deadline exceeded'):
                host.run()
            read.assert_not_called()
