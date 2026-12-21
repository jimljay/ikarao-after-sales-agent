import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone
from unittest.mock import patch
from app.operations import OperationsStore
from app import zoom_phone
from app import zoom_user_history as h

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
            self.assertEqual(sum(bool(r.get('audio_ready')) for r in records),3)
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
        import json
        import httpx
        from scripts.sync_zoom_user_history import run
        path=Path(tempfile.mkdtemp())/'grant.json'
        self.addCleanup(lambda:(path.unlink(missing_ok=True),path.parent.rmdir()))
        path.write_text(json.dumps(dict(scope=h.SCOPE,owner='owner802',client_id='public',refresh_token='fixture1')))
        segment=base64.urlsafe_b64encode(b'{"uid":"owner802"}').decode().rstrip('=')
        forbidden=False
        def send(req):
            if req.url.host=='zoom.us':
                self.assertIn(b'grant_type=refresh_token',req.content)
                return httpx.Response(200,json=dict(scope=h.SCOPE,access_token='x.'+segment+'.x',refresh_token='fixture2',expires_in=3600))
            self.assertEqual(req.url.path,'/v2/phone/users/me/call_history')
            return httpx.Response(403 if forbidden else 200,json=dict(call_elements=[self.row(2)]))
        with httpx.Client(transport=httpx.MockTransport(send)) as client,patch.dict('os.environ',ZOOM_PHONE_EXTENSION='802'):
            self.assertEqual(run(client,self.store,self.target,path,self.now),1)
            self.assertEqual(json.loads(path.read_text())['refresh_token'],'fixture2')
            forbidden=True
            with self.assertRaises(httpx.HTTPStatusError):
                run(client,self.store,self.target,path,self.now+120)
            self.assertEqual(h.merge(self.store.get(h.key(self.target)),[],(),self.now+121),[])
            self.assertNotIn('access_token',json.loads(path.read_text()))
    def test_scope_mismatch_makes_zero_requests(self):
        import json
        from scripts.sync_zoom_user_history import run
        from unittest.mock import Mock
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
        import httpx
        from scripts.sync_zoom_user_history import read_once
        def serve(request):
            self.assertEqual(request.url.path, '/v2/phone/users/me/call_history')
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            return httpx.Response(200,json={'call_elements':[self.row(1,callee_user_id='owner802'),self.row(2,callee_user_id='else')]})
        with patch.dict('os.environ',ZOOM_PHONE_EXTENSION='802'), httpx.Client(transport=httpx.MockTransport(serve)) as client:
            self.assertEqual(read_once(client,self.store,self.target,'synthetic','owner802',self.now),1)
            with self.assertRaises(ValueError):
                read_once(client,self.store,self.target,'synthetic','other',self.now+1)
            self.assertEqual(read_once(client,self.store,self.target,'','owner802',self.now+2),0)
            self.assertEqual(self.store.get(h.key(self.target))['rows'],[])

    def test_oversized_oauth_preserves_snapshot_and_grant(self):
        import json
        import httpx
        from scripts.sync_zoom_user_history import run

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))
        grant = json.dumps(dict(scope=h.SCOPE, owner='owner802', client_id='public', refresh_token='fixture'))

        def serve(request):
            self.assertEqual(request.url.host, 'zoom.us')
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            return httpx.Response(200, content=b'{}'.ljust(64 * 1024 + 1))

        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', ZOOM_PHONE_EXTENSION='802'):
            path = Path(directory) / 'grant.json'
            path.write_text(grant)
            with httpx.Client(transport=httpx.MockTransport(serve)) as client:
                with self.assertRaisesRegex(ValueError, 'too large'):
                    run(client, self.store, self.target, path, self.now + 120)
            self.assertEqual(path.read_text(), grant)
            self.assertEqual(self.store.get(h.key(self.target)), saved)

    def test_oversized_second_history_page_preserves_snapshot(self):
        import json
        import httpx
        from scripts.sync_zoom_user_history import read_once, run

        h.reconcile(lambda *a: dict(call_elements=[self.row(0)]), self.store, self.target, self.now)
        saved = self.store.get(h.key(self.target))

        def serve(request):
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            if request.url.params.get('next_page_token') == 'next':
                return httpx.Response(200, content=b'{"call_elements":[]}'.ljust(2 * 1024 * 1024 + 1))
            return httpx.Response(200, json=dict(call_elements=[self.row(1)], next_page_token='next'))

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

    def test_history_stream_deadline(self):
        import httpx
        from scripts import sync_zoom_user_history as worker

        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        with httpx.Client(transport=transport) as client, patch.object(worker, 'time') as clock:
            clock.monotonic.side_effect = [0.0, 20.1]
            with self.assertRaises(TimeoutError):
                worker._read_json_stream(client, 'GET', 'https://example.test/', maximum=2)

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
            clock.monotonic.side_effect = [0.0, 20.1]
            with self.assertRaises(TimeoutError):
                host._read_limited_json(BytesIO(b'{}'))
