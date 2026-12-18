"""Offline, synthetic tests for the question 210 channel projection."""
import json
import os
import socket
import unittest
from unittest.mock import Mock, call, patch

import httpcore
import httpx
import test_api
import test_workbench
import test_photo_serial
from app import shipment_channel as shipment
from app import company_device_lookup as devices
from app import lookup_service_auth as auth


SERIAL = 'BKX1f14820573619'
SECOND = 'BKX1z24930684720'
CONFIG = {'origin':'https://metabase.example.test','mailbox_ids':['default']}
ADDRESSES = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, 443))
             for ip in ('192.0.2.1', '192.0.2.2')]


def data(rows):
    return {'status':'completed','data':{'cols':[{'name':'sn'}, {'name':'channel'}], 'rows':rows}}


class LookupDeadlines(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, METABASE_API_KEY='', COMPANY_SN_PRODUCTION_AUTHORIZATION=''))
        self.enterContext(patch.object(auth, 'account', return_value=('test-user', 'test-password')))
        self.clock = self.enterContext(patch.object(auth, 'time'))
        self.enterContext(patch.object(shipment, 'time', self.clock))
        self.enterContext(patch.object(devices, 'time', self.clock))
        self.clock.monotonic.return_value = 10

    def guarded_body(self, chunks=()):
        yield from chunks
        self.fail('read past the last permitted response chunk')

    def slow_drip(self):
        yield b'{'
        self.clock.monotonic.return_value = 13
        yield b' '
        self.fail('read another byte after the deadline')

    def test_login_rejects_encoded_response_before_reading(self):
        def server(request):
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            return httpx.Response(200, headers={'Content-Encoding': 'gzip'}, content=self.guarded_body())
        with httpx.Client(transport=httpx.MockTransport(server)) as client:
            with self.assertRaisesRegex(auth.LoginError, '^authentication_unavailable$'):
                with auth.service_headers(client, CONFIG['origin'], system='metabase', deadline=12):
                    self.fail('encoded login accepted')

    def test_login_rejects_first_chunk_over_16384_without_draining(self):
        body = b'{"id":"session"}'.ljust(16384)
        for extra in (1, 4096):
            with self.subTest(extra_bytes=extra):
                chunks = [body[:-1], body[-1:], b' ' * extra]
                response = httpx.Response(200, content=self.guarded_body(chunks))
                with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
                    with self.assertRaisesRegex(auth.LoginError, '^authentication_unavailable$'):
                        with auth.service_headers(client, CONFIG['origin'], system='metabase', deadline=12):
                            self.fail('oversized login accepted')
                    self.assertTrue(response.is_closed)

    def test_login_deadline_before_request_and_between_chunks(self):
        response = httpx.Response(200, content=self.slow_drip())
        requests = []
        def server(request):
            requests.append(request.url.path)
            return response
        with httpx.Client(transport=httpx.MockTransport(server)) as client:
            for deadline, expected in ((10, []), (12, ['/api/session'])):
                with self.subTest(deadline=deadline), self.assertRaises(httpx.TimeoutException):
                    with auth.service_headers(client, CONFIG['origin'], system='metabase', deadline=deadline):
                        self.fail('expired login accepted')
                self.assertEqual(requests, expected)
            self.assertTrue(response.is_closed)

    def test_logout_clamps_remaining_time_and_closes_unread_even_on_error(self):
        def server(request):
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            if request.method == 'POST':
                body = b'{"id":"session"}'.ljust(16384)
                return httpx.Response(200, content=iter([body[:8192], body[8192:]]))
            self.assertEqual((request.method, request.url.path), ('DELETE', '/api/session'))
            self.assertEqual(request.extensions['timeout'], httpx.Timeout(expected).as_dict())
            return logout
        with httpx.Client(transport=httpx.MockTransport(server)) as client:
            for now, expected in ((11, 1.0), (13.25, 0.75), (13.9, 0.2), (15, 0.2)):
                with self.subTest(now=now):
                    self.clock.monotonic.return_value = 10
                    logout = httpx.Response(200, content=self.guarded_body())
                    with self.assertRaisesRegex(RuntimeError, 'dataset failed'):
                        with auth.service_headers(client, CONFIG['origin'], system='metabase', deadline=14):
                            self.clock.monotonic.return_value = now
                            raise RuntimeError('dataset failed')
                    self.assertTrue(logout.is_closed)

    def test_logout_skipped_past_one_second_grace_period(self):
        def server(request):
            self.assertEqual(request.method, 'POST')
            return httpx.Response(200, json={'id': 'session'})
        with httpx.Client(transport=httpx.MockTransport(server)) as client:
            with auth.service_headers(client, CONFIG['origin'], system='metabase', deadline=12):
                self.clock.monotonic.return_value = 13.01

    def mock_transport(self, server):
        transport = httpx.MockTransport(server)
        self.enterContext(patch.object(httpx, 'HTTPTransport', return_value=transport))
        return transport

    def test_partial_headers_cannot_restart_socket_budget_after_tls(self):
        config = {'environment': 'production', 'url': devices.PRODUCTION_URL}
        for fetch, cfg, key, expected in (
                (devices.fetch, config, 'static', [2, 1]),
                (devices.fetch, config, '', [2, 2, 1]),
                (shipment.fetch, CONFIG, '', [2, 2, 1])):
            with self.subTest(url=cfg, static=bool(key)):
                self.clock.monotonic.return_value = 10
                tls = Mock(spec=httpcore.NetworkStream)
                tls.get_extra_info.return_value = None
                timeouts = []
                def drip(max_bytes, timeout):
                    timeouts.append(timeout)
                    self.assertLessEqual(len(timeouts), len(expected))
                    self.clock.monotonic.return_value += 1
                    return b'HTTP/1.1 200 OK\r\nX-Slow: ' if len(timeouts) == 1 else b'x'
                tls.read.side_effect = drip
                # Exercise the real httpx transport, pool and HTTP/1.1 parser offline.
                with patch.dict(os.environ, COMPANY_SN_PRODUCTION_AUTHORIZATION=key), \
                        patch.object(socket, 'getaddrinfo', return_value=ADDRESSES[:1]), \
                        patch.object(socket, 'socket'), \
                        patch.object(auth.SyncStream, 'start_tls', return_value=tls):
                    self.assertEqual(fetch(cfg, SERIAL, deadline=12)['reason'], 'timeout')
                self.assertEqual(timeouts, expected)
                tls.close.assert_called_once()

    def test_deadline_clamps_tcp_tls_and_writes_and_preserves_shorter_timeouts(self):
        backend = auth._DeadlineBackend(12)
        tls = Mock(spec=httpcore.NetworkStream)
        with patch.object(socket, 'getaddrinfo', return_value=ADDRESSES[:1]) as resolve, \
                patch.object(socket, 'socket') as make_socket, \
                patch.object(auth.SyncStream, 'start_tls', return_value=tls) as start_tls:
            stream = backend.connect_tcp('example.test', 443, timeout=9)
            tcp = make_socket.return_value
            tcp.settimeout.assert_called_once_with(2)
            self.clock.monotonic.return_value = 11
            secure = stream.start_tls(None, server_hostname='example.test')
            start_tls.assert_called_once_with(None, server_hostname='example.test', timeout=1)
            secure.write(b'a', timeout=0.25)
            tls.write.assert_called_once_with(b'a', timeout=0.25)
            self.clock.monotonic.return_value = 11.5
            secure.write(b'b')
            tls.write.assert_called_with(b'b', timeout=0.5)
            self.clock.monotonic.return_value = 12
            with self.assertRaisesRegex(httpcore.WriteTimeout, 'deadline'):
                secure.write(b'c')
            with self.assertRaisesRegex(httpcore.ReadTimeout, 'deadline'):
                secure.read(1)
            with self.assertRaisesRegex(httpcore.ConnectTimeout, 'deadline'):
                secure.start_tls(None)
            with self.assertRaisesRegex(httpcore.ConnectTimeout, 'deadline'):
                backend.connect_tcp('example.test', 443)
            resolve.assert_called_once_with('example.test', 443, type=socket.SOCK_STREAM)
            make_socket.assert_called_once()
            tcp.connect.assert_called_once_with(ADDRESSES[0][-1])
            self.assertEqual(tls.write.call_count, 2)
            tls.read.assert_not_called()
            tls.start_tls.assert_not_called()

    def test_connect_tcp_shares_deadline_across_resolved_addresses(self):
        def resolve(host, port, type):
            self.clock.monotonic.return_value = 10.25
            return ADDRESSES

        def fail_first(address):
            self.clock.monotonic.return_value = failed_at
            raise ConnectionRefusedError()

        for timeout, first_budget, failed_at in ((9, 1.75, 11.5), (1, 1, 11.5), (9, 1.75, 12)):
            first, second = Mock(), Mock()
            first.connect.side_effect = fail_first
            self.clock.monotonic.return_value = 10
            backend = auth._DeadlineBackend(12)
            with self.subTest(timeout=timeout, failed_at=failed_at), \
                    patch.object(socket, 'getaddrinfo', side_effect=resolve), \
                    patch.object(socket, 'socket', side_effect=[first, second]) as make_socket:
                if failed_at == 12:
                    with self.assertRaisesRegex(httpcore.ConnectTimeout, '^deadline$'):
                        backend.connect_tcp('example.test', 443, timeout=timeout)
                    make_socket.assert_called_once()
                    second.connect.assert_not_called()
                else:
                    stream = backend.connect_tcp('example.test', 443, timeout=timeout)
                    self.assertEqual(second.method_calls, [
                        call.settimeout(0.5), call.connect(ADDRESSES[1][-1]),
                        call.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)])
                    stream.close()
                    second.close.assert_called_once()
                self.assertEqual(first.method_calls, [
                    call.settimeout(first_budget), call.connect(ADDRESSES[0][-1]), call.close()])

    def test_shipment_deadline_during_login_before_dataset_and_during_body(self):
        def server(request):
            requests.append((request.method, request.url.path))
            if request.method == 'DELETE':
                return httpx.Response(204)
            if request.url.path == '/api/session':
                self.assertEqual(request.extensions['timeout'], httpx.Timeout(2).as_dict())
                self.clock.monotonic.return_value = login_end
                return httpx.Response(200, json={'id': 'session'})
            self.assertEqual(request.extensions['timeout'], httpx.Timeout(0.5).as_dict())
            return httpx.Response(200, content=self.slow_drip())
        self.mock_transport(server)
        login, dataset, logout = ('POST', '/api/session'), ('POST', '/api/dataset'), ('DELETE', '/api/session')
        for login_end, expected in ((13, [login]), (12, [login, logout]), (11.5, [login, dataset, logout])):
            with self.subTest(login_end=login_end):
                requests = []
                self.clock.monotonic.return_value = 10
                self.assertEqual(shipment.fetch(CONFIG, SERIAL, deadline=12), shipment.result('error', 'timeout'))
                self.assertEqual(requests, expected)

    def test_device_deadline_after_login_and_during_body_with_bounded_timeout(self):
        config = {'environment': 'production', 'url': devices.PRODUCTION_URL}
        def server(request):
            path = request.url.path
            requests.append(path)
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            if path == '/login':
                self.clock.monotonic.return_value = login_end
                return httpx.Response(200, json={'code': 200, 'token': 'session'})
            if path == '/logout':
                return httpx.Response(204)
            self.assertEqual(request.extensions['timeout'], httpx.Timeout(expected).as_dict())
            return httpx.Response(200, content=self.slow_drip())
        transport = self.mock_transport(server)
        for login_end, expected in ((12, None), (11.95, 0.1), (11.5, 0.5), (8, 2.0)):
            with self.subTest(login_end=login_end):
                requests = []
                self.clock.monotonic.return_value = 7
                self.assertEqual(devices.fetch(config, SERIAL, transport=transport, deadline=12),
                                 devices.result('error', 'timeout'))
                self.assertEqual(requests, ['/login', '/logout'] if expected is None else
                                 ['/login', '/sysDevice/list', '/logout'])

    def test_production_401_retry_shares_original_deadline(self):
        config = {'environment': 'production', 'url': devices.PRODUCTION_URL}
        def server(request):
            path = request.url.path
            requests.append((path, request.extensions['timeout']))
            if path == '/login':
                self.clock.monotonic.return_value += 0.25
                return httpx.Response(200, json={'code': 200, 'token': 'session'})
            if path == '/logout':
                if len(requests) == 3:
                    self.clock.monotonic.return_value = logout_end
                return httpx.Response(204)
            if len(requests) == 2:
                self.clock.monotonic.return_value = 11
                return httpx.Response(401)
            self.clock.monotonic.return_value = 13
            return httpx.Response(401)
        transport = self.mock_transport(server)
        first = [('/login', 2), ('/sysDevice/list', 1.75), ('/logout', 1)]
        retry = [('/login', 0.75), ('/sysDevice/list', 0.5), ('/logout', 0.2)]
        for logout_end, expected in ((12, first), (11.25, first + retry)):
            with self.subTest(logout_end=logout_end):
                requests = []
                self.clock.monotonic.return_value = 10
                self.assertEqual(devices.fetch(config, SERIAL, transport=transport, deadline=12),
                                 devices.result('error', 'timeout'))
                self.assertEqual(requests, [(path, httpx.Timeout(t).as_dict()) for path, t in expected])


class Shipment(unittest.TestCase):
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    ready = test_api.TestAPI.ready
    fixture = test_photo_serial.SerialPhoto.fixture
    profile = test_photo_serial.SerialPhoto.profile

    def transport(self, server):
        env = patch.dict(os.environ, METABASE_SHIPMENT_CONFIG=json.dumps(CONFIG),
                         METABASE_API_KEY='synthetic',COMPANY_SN_LOOKUP_CONFIG='')
        env.start()
        self.addCleanup(env.stop)
        factory = patch.object(httpx,'HTTPTransport', return_value=httpx.MockTransport(server))
        factory.start()
        self.addCleanup(factory.stop)

    def save(self, result, fields):
        return self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json={
            'email':result['email'],'fields':fields,'purchases':[],'confirmed':True,
            'revision':result['profile']['revision'],'inquiry_revision':result['inquiry']['revision']})

    def test_real_profile_and_manual_edits_and_independent_sources(self):
        seen = []
        def server(request):
            self.assertEqual(str(request.url), CONFIG['origin']+'/api/dataset')
            self.assertEqual(request.headers['X-API-Key'],'synthetic')
            body=json.loads(request.content)
            q=body['query']
            self.assertEqual(q['source-table'],'card__210')
            self.assertEqual([f[1] for f in q['fields']],['sn','channel'])
            self.assertEqual(q['filter'][1][:2],['=',q['fields'][0]])
            self.assertEqual(q['filter'][2],['not-empty',q['fields'][1]])
            sn=q['filter'][1][2]
            seen.append(sn)
            channel='亚马逊' if sn==SERIAL else '沃尔玛'
            return httpx.Response(200,json=data([[sn,channel],[sn,channel],[sn.swapcase(),'线下']]))
        self.transport(server)
        self.fixture(text='My Break X1 is not working. Serial Number: '+SERIAL)
        with patch.object(devices,'fetch',side_effect=AssertionError('activation service was called')):
            first=self.profile()
            self.assertEqual(first['profile']['product_summary']['channel'],'Amazon')
            self.assertEqual(first['profile']['product_summary_sources']['channel']['method'],'metabase_shipment')
            self.assertEqual(first['activation']['status'],'unconfigured')
            self.profile()
            self.assertEqual(seen,[SERIAL])
            edited=self.save(first,{'serial_number':SECOND})
            self.assertEqual(edited.json()['shipment_channel']['channel'],'沃尔玛')
            changed=self.profile()
            self.assertEqual(changed['profile']['product_summary']['channel'],'Walmart')
            self.assertEqual(self.save(changed,{'channel':'经销商核实'}).status_code,422)
            self.assertEqual(self.save(changed,{'channel':'线下'}).status_code,200)
            manual=self.profile()
            self.assertEqual(manual['profile']['product_summary']['channel'],'线下、Walmart')
            self.assertEqual(manual['profile']['product_summary_sources']['channel']['base_source']['method'],'manual')
            self.assertEqual(self.save(manual,{'channel':''}).status_code,200)
            self.assertNotIn('channel',self.profile()['profile']['product_summary'])
            self.assertEqual(seen,[SERIAL,SECOND])
        self.gmail.send_review_snapshot.assert_not_called()

    def test_raw_values_empty_conflict_and_bad_result(self):
        for value in shipment.CHANNELS:
            with self.subTest(value=value):
                self.assertEqual(shipment.extract(data([[SERIAL,None],[SERIAL,' '],[SERIAL,value],[SERIAL,value]]),SERIAL)['channel'],value)
        for rows,expected in (([], 'not_found'),([[SERIAL,'\t']], 'not_found'),
                              ([[SERIAL[:-1],'沃尔玛'],[SERIAL.lower(),'线下']],'not_found'),
                              ([[SERIAL,'独立站'],[SERIAL,'线下']],'found'),
                              ([[SERIAL,'线上-亚马逊']],'unrecognized'),
                              ([[SERIAL,'亚马逊 ']],'unrecognized')):
            self.assertEqual(shipment.extract(data(rows),SERIAL)['status'],expected)
        self.assertEqual(shipment.extract(data([[SERIAL,'亚马逊']] * (shipment.MAX_ROWS+1)), SERIAL)['reason'],'incomplete_result')
        response=data([[SERIAL,'亚马逊']])
        response['data']['cols'][1]['name']='erp_remark'
        self.assertEqual(shipment.extract(response,SERIAL)['reason'],'unexpected_columns')

    def test_multiple_original_channels_keep_scoped_evidence_without_duplicate(self):
        rows = [[SERIAL,'线下'],[SERIAL,'沃尔玛'],[SERIAL,'沃尔玛'],[SECOND,'独立站'],[SERIAL,None]]
        report = dict(shipment.extract(data(rows), SERIAL), serial_number=SERIAL, message_id='m')
        self.assertCountEqual(report['channels'],['线下','沃尔玛'])
        source = {'thread_id':'t','message_id':'m','method':'customer_mail'}
        profile = {'product_summary':{'serial_number':SERIAL,'channel':'沃尔玛'},'ambiguous_fields':[],
                   'product_summary_sources':{'channel':source}}
        for _ in range(2):
            shipment.supplement(profile,{'latest_message_id':'m'},'t',report)
            self.assertEqual(profile['product_summary']['channel'],'Walmart、线下')
            self.assertEqual(profile['product_summary_sources']['channel']['base_source'],source)

    def test_equivalent_customer_and_report_names_keep_both_origins(self):
        for customer, reported in [('Amazon','亚马逊'),('WALMART','沃尔玛')]:
            src = {'method':'manual','thread_id':'t'}
            profile = {'product_summary':{'channel':customer,'serial_number':SERIAL},
                       'product_summary_sources':{'channel':src},'ambiguous_fields':[]}
            shipment.supplement(profile,{'latest_message_id':'m'},'t',
                dict(status='found',message_id='m',serial_number=SERIAL,channels=[reported]))
            self.assertEqual(profile['product_summary']['channel'],customer.title())
            evidence = profile['product_summary_sources']['channel']
            self.assertEqual((evidence['base_source'],evidence['reported_values']),(src,[reported]))

    def test_empty_report_keeps_only_the_prior_same_ticket_and_serial_reading(self):
        rows = [[SERIAL,'亚马逊']]
        self.transport(lambda req: httpx.Response(200,json=data(rows)))
        self.fixture(text='Serial Number: '+SERIAL)
        first = self.profile()
        self.assertEqual(first['profile']['product_summary']['channel'],'Amazon')
        from app.feature_routes import store
        with store().db() as db:
            db.execute('UPDATE company_serial_cache SET until=0')
        rows.clear()
        retained = self.profile()
        self.assertEqual(retained['shipment_channel']['status'],'not_found')
        self.assertTrue(retained['shipment_channel']['retained'])
        self.assertEqual(retained['profile']['product_summary']['channel'],'Amazon')
        other = self.save(retained,{'serial_number':SECOND}).json()
        self.assertNotIn('retained',other['shipment_channel'])
        self.assertFalse(self.profile()['profile']['product_summary'].get('channel'))

    def test_denied_timeout_disabled_and_prefix(self):
        def fail(req):
            raise httpx.ReadTimeout('synthetic')
        self.transport(fail)
        self.fixture(text='My model prefix is BKX1.')
        self.assertNotEqual(self.profile()['shipment_channel']['status'],'found')
        self.fixture(text='Serial Number: '+SERIAL)
        self.assertEqual(self.profile()['shipment_channel']['reason'],'timeout')
        with patch.dict(os.environ,METABASE_API_KEY=''):
            self.assertEqual(self.profile()['shipment_channel']['reason'],'missing_service_authorization')
        with patch.dict(os.environ,METABASE_SHIPMENT_CONFIG=json.dumps(dict(CONFIG,mailbox_ids=['other']))):
            self.assertEqual(self.profile()['shipment_channel']['reason'],'mailbox_not_enabled')

    def test_channel_cleared_while_lookup_in_flight(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        self.fixture(text='Serial Number: '+SERIAL)
        profile=self.profile()
        entered, release = Event(), Event()
        def slow(req):
            entered.set()
            self.assertTrue(release.wait(6))
            return httpx.Response(200,json=data([[SERIAL,'沃尔玛']]))
        self.transport(slow)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(self.profile)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.save(profile,{'channel':''}).status_code,200)
            finally:
                release.set()
            self.assertNotIn('channel',pending.result()['profile']['product_summary'])

    def test_metabase_password_session_202_and_logout(self):
        paths=[]
        def server(req):
            paths.append((req.method,req.url.path))
            if req.url.path=='/api/session' and req.method=='POST':
                self.assertEqual(json.loads(req.content),{'username':'test-user','password':'test-password'})
                return httpx.Response(200,json={'id':'synthetic-session'})
            self.assertEqual(req.headers['X-Metabase-Session'],'synthetic-session')
            self.assertNotIn('X-API-Key',req.headers)
            if req.method=='DELETE':
                return httpx.Response(204)
            return httpx.Response(202,json=data([[SERIAL,'独立站']]))
        self.transport(server)
        self.fixture(text='Serial Number: '+SERIAL)
        with patch.dict(os.environ, METABASE_API_KEY='',METABASE_USERNAME='test-user',METABASE_PASSWORD='test-password'):
            self.assertEqual(self.profile()['shipment_channel']['channel'],'独立站')
        self.assertEqual(paths,[('POST','/api/session'),('POST','/api/dataset'),('DELETE','/api/session')])

    def test_official_password_session_is_independent_and_only_used_at_verified_origin(self):
        paths=[]
        def server(req):
            paths.append(req.url.path)
            self.assertEqual(req.url.host,'admin-api.ikarao.com')
            if req.url.path=='/login':
                self.assertEqual(json.loads(req.content),{'username':'test-user','password':'test-password'})
                return httpx.Response(200,json={'code':200,'token':'synthetic-session'})
            self.assertEqual(req.headers['Authorization'],'Bearer synthetic-session')
            if req.url.path=='/logout':
                return httpx.Response(200,json={'code':200})
            return httpx.Response(200,json={'code':200,'data':{'records':[{'sn':SERIAL,'actAt':'2026-12-01'}],'total':1}})
        with patch.dict(os.environ,COMPANY_SN_PRODUCTION_AUTHORIZATION='',COMPANY_SN_PRODUCTION_USERNAME='test-user',
                        COMPANY_SN_PRODUCTION_PASSWORD='test-password'),patch.object(httpx,'HTTPTransport',
                        side_effect=AssertionError('injected mock transport was ignored')):
            config={'environment':'production','url':devices.PRODUCTION_URL}
            self.assertEqual(devices.fetch(config,SERIAL,transport=httpx.MockTransport(server))['first_activated_at'],'2026-12-01')
            self.assertEqual(paths,['/login','/sysDevice/list','/logout'])
