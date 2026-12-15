"""Direct format-based use of current image evidence, with no Gmail or live upstream."""
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import test_api
import test_photo_serial
from app import company_device_lookup as devices, document_reading as docs, feature_routes, image_evidence, mail_sync
from app.customer_inquiry import read

SN='GDS2b24990200123'


class VerifySerial(unittest.TestCase):
    setUp=test_photo_serial.SerialPhoto.setUp
    tearDown=test_photo_serial.SerialPhoto.tearDown
    ready=test_api.TestAPI.ready
    fixture=test_photo_serial.SerialPhoto.fixture
    profile=test_photo_serial.SerialPhoto.profile

    def service(self, answer):
        self.calls=[]
        def handler(request):
            serial=json.loads(request.content)['sn']
            self.calls.append(serial)
            return answer(serial)
        config=dict(environment='production',url=devices.PRODUCTION_URL,mailbox_ids=['default'])
        for guard in (patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),
                                 COMPANY_SN_PRODUCTION_AUTHORIZATION='synthetic'),
                      patch.object(httpx,'HTTPTransport',side_effect=lambda **kw:httpx.MockTransport(handler))):
            guard.start()
            self.addCleanup(guard.stop)

    def picture(self, serial=SN, **extra):
        meta=self.fixture(text='Here is the requested photo from my Shell S2.')
        row=image_evidence.local(dict(**meta,kind='image',thread_id='t1',status='read',engine='tesseract',
                                      text='SN: '+serial,confidence=None,image_engine=docs.IMAGE_ENGINE))
        mail_sync.store().save_message_reading('t1',docs.ENGINE,{**row,**extra})

    @staticmethod
    def page(rows):
        return httpx.Response(200,json={'code':200,'data':{'total':len(rows),'records':rows}})

    def test_saved_photo_fills_on_first_open_without_activation(self):
        self.service(lambda sn:self.page([{'sn':sn.upper(),'actAt':None}]))
        self.picture()
        first=self.profile()
        self.assertEqual(first['profile']['product_summary']['serial_number'],SN)
        proof=first['profile']['product_summary_sources']['serial_number']
        self.assertEqual((proof['method'],proof['message_id'],proof['index'],proof['attachment']),
                         ('attachment_format','m-t1',0,'label.png'))
        self.assertIsNone(first['activation']['first_activated_at'])
        self.assertEqual(first['activation']['status'],'found')
        self.assertEqual(self.profile()['inquiry']['revision'],first['inquiry']['revision'])
        self.assertEqual(self.calls,[SN])
        self.gmail.read_review_thread.assert_not_called()

    def test_activation_outcome_does_not_remove_photo_serial(self):
        for response,status in [(self.page([]),'not_found'),(self.page([{'sn':SN},{'sn':SN.upper()}]),'conflict'),
                                (httpx.Response(429),'error'),(httpx.Response(403),'error')]:
            with self.subTest(status=status):
                self.service(lambda _,r=response:r)
                self.picture()
                with feature_routes.store().db() as db:
                    db.execute('CREATE TABLE IF NOT EXISTS company_serial_cache(key TEXT PRIMARY KEY,token TEXT,until REAL,payload TEXT)')
                    db.execute('DELETE FROM company_serial_cache')
                result=self.profile()
                self.assertEqual(result['activation']['status'],status)
                self.assertEqual(result['profile']['product_summary']['serial_number'],SN)
                self.assertFalse(read(feature_routes.store(),'t1',result['email']).get('verified_attachment_sn'))
                self.assertEqual(self.profile()['activation']['status'],status)
                self.assertEqual(self.calls,[SN])

    def test_invalid_upstream_timestamp_does_not_invalidate_registered_number(self):
        self.service(lambda sn:self.page([{'sn':sn,'actAt':'invalid date'}]))
        self.picture()
        result=self.profile()
        self.assertEqual(result['activation']['status'],'error')
        self.assertIsNone(result['activation']['first_activated_at'])
        self.assertEqual(result['profile']['product_summary']['serial_number'],SN)

    def test_no_service_required_for_both_encoding_styles(self):
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=''):
            for code in ('BKX012608010345','GDS2b24990200123','SLS03987654321'):
                self.picture(code)
                self.data['turns'][0]['body']='Here is my serial photo.'
                mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
                result=self.profile()
                self.assertEqual(result['activation']['status'],'unconfigured')
                self.assertEqual(result['profile']['product_summary']['serial_number'],code)
                self.assertEqual(result['profile']['product_summary_sources']['serial_number']['method'],'attachment_format')

    def test_multiple_distinct_numbers_and_prefix_only_do_not_fill(self):
        self.service(lambda sn:self.page([]))
        for value in ('BKS2', SN+'\nSN: GDS2b24990200321'):
            self.picture(value)
            self.assertFalse(self.profile()['profile']['product_summary'].get('serial_number'))
        self.assertEqual(self.calls,[])

    def test_new_message_during_lookup_cannot_inherit_or_apply_proof(self):
        entered,release=threading.Event(),threading.Event()
        def wait(sn):
            entered.set()
            release.wait(5)
            return self.page([{'sn':sn,'actAt':None}])
        self.picture()
        self.service(wait)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.client.get,'/review/threads/t1/customer-profile',headers=test_api.HEADERS)
            try:
                self.assertTrue(entered.wait(5))
                old=self.data['turns'][0]
                self.data['turns'].append({**old,'id':'new-message','body':'I have another question.','attachments':[]})
                mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
            finally:release.set()
            self.assertEqual(future.result().status_code,409)
        self.assertFalse(self.profile()['profile']['product_summary'].get('serial_number'))

    def test_manual_clear_during_lookup_and_reopen(self):
        entered,release=threading.Event(),threading.Event()
        def wait(sn):
            entered.set()
            release.wait(5)
            return self.page([{'sn':sn,'actAt':'2026-02-01'}])
        self.picture()
        before=self.profile()
        self.service(wait)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.profile)
            try:
                self.assertTrue(entered.wait(5))
                saved=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json={
                    'email':before['email'],'fields':{'serial_number':''},'purchases':[],'confirmed':True,
                    'revision':before['profile']['revision'],'inquiry_revision':before['inquiry']['revision']})
                self.assertEqual(saved.status_code,200,saved.text)
            finally:release.set()
            self.assertFalse(future.result()['profile']['product_summary'].get('serial_number'))
        self.assertFalse(self.profile()['profile']['product_summary'].get('serial_number'))
        self.assertEqual(self.calls,[SN])

    def test_conflicts_other_message_or_attachment_are_not_searched(self):
        self.service(lambda sn:self.page([{'sn':sn}]))
        for changes in ({'serial_conflict':True},{'barcode_conflict':True},{'thread_id':'another'}):
            self.picture(**changes)
            self.assertFalse(self.profile()['profile']['product_summary'].get('serial_number'))
        self.assertEqual(self.calls,[])
