"""Offline, synthetic tests for the question 210 channel projection."""
import json
import os
import unittest
from unittest.mock import patch

import httpx
import test_api
import test_workbench
import test_photo_serial
from app import shipment_channel as shipment
from app import company_device_lookup as devices


SERIAL = 'BKX1f14820573619'
SECOND = 'BKX1z24930684720'
CONFIG = {'origin':'https://metabase.example.test','mailbox_ids':['default']}


def data(rows):
    return {'status':'completed','data':{'cols':[{'name':'sn'}, {'name':'channel'}], 'rows':rows}}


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
        client = httpx.Client
        factory = patch.object(httpx,'Client', side_effect=lambda **kw:client(transport=httpx.MockTransport(server),**kw))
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
        client=httpx.Client
        with patch.dict(os.environ,COMPANY_SN_PRODUCTION_AUTHORIZATION='',COMPANY_SN_PRODUCTION_USERNAME='test-user',
                        COMPANY_SN_PRODUCTION_PASSWORD='test-password'),patch.object(httpx,'Client',
                        side_effect=lambda **kw:client(transport=httpx.MockTransport(server),**kw)):
            config={'environment':'production','url':devices.PRODUCTION_URL}
            self.assertEqual(devices.fetch(config,SERIAL,transport=httpx.MockTransport(server))['first_activated_at'],'2026-12-01')
            self.assertEqual(paths,['/login','/sysDevice/list','/logout'])
