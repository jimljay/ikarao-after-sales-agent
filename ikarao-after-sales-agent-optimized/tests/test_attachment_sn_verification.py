"""Direct format-based use of current image evidence, with no Gmail or live upstream."""
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_api
import test_photo_serial
from app.attachment_sn_verification import observation
from app import company_device_lookup as devices, document_reading as docs, feature_routes, image_evidence, mail_sync
from app import customer_inquiry, customer_profiles
from app.customer_inquiry import read

SN='GDS2b24990200123'
MANUAL_SN='GDS2b24990200234'
PHOTO_SN='GDS2b24990200345'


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
        self.save_reading(meta,serial,**extra)

    def save_reading(self, meta, serial, **extra):
        row=image_evidence.local(dict(**meta,kind='image',thread_id='t1',status='read',engine='tesseract',
                                      text='SN: '+serial,confidence=None,image_engine=docs.IMAGE_ENGINE))
        mail_sync.store().save_message_reading('t1',docs.ENGINE,{**row,**extra})

    def shell_profile_from(self, source_mid):
        # Cite only the selected device, even when the latest turn has no model name.
        async def resolve_shell(*,user_prompt,**kwargs):
            facts=json.loads(user_prompt)['facts']
            return SimpleNamespace(raw_text=json.dumps({
                'models':[{'name':'Shell S2','message_id':source_mid}],
                'issue':'Shell S2 follow-up','reason':'Customer refers to the device in '+source_mid,
                'fact_ids':[key for key,(mid,_,_) in facts.items() if mid==source_mid]}))

        provider=SimpleNamespace(generate_with_tools=resolve_shell)
        with patch('app.inquiry_resolution.build_llm_provider',return_value=provider):
            result=self.profile()
        self.assertEqual(result['inquiry']['resolution_status'],'resolved')
        return result

    def manual_followup(self, *, clear=False, swap=False, photo=True, first_ocr=False):
        archive=mail_sync.store()
        state={'reply_state':'pending','customer':'alex@example.com'}
        first=self.data['turns'][0]
        label=dict(filename='label.png',mime_type='image/png')
        first.update(id='m1',body='My Shell S2 stopped working.',attachments=[label] if first_ocr else [])
        if not first_ocr:
            first['body']+=' Serial Number: '+SN
        archive.save(self.data,state,[])
        if first_ocr:
            self.save_reading(dict(label,message_id='m1',index=0),SN)
        current=self.profile()
        self.assertEqual(current['profile']['product_summary']['serial_number'],SN)
        if first_ocr:
            self.assertEqual(current['profile']['product_summary_sources']['serial_number']['method'],'attachment_format')
        for value in ([MANUAL_SN,''] if clear else [MANUAL_SN]):
            saved=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json={
                'email':current['email'],'fields':{'serial_number':value},'purchases':[],'confirmed':True,
                'revision':current['profile']['revision'],'inquiry_revision':current['inquiry']['revision']})
            self.assertEqual(saved.status_code,200,saved.text)
            current=self.profile()
            self.assertEqual(current['profile']['product_summary'].get('serial_number',''),value)
            self.assertEqual(current['profile']['sources']['serial_number']['message_id'],'m1')

        body='换个设备，还是 Shell S2。' if swap else 'My Shell S2 still fails.'
        if first_ocr:
            body='When will it ship?'
        self.data['turns'].append({**first,'id':'m2','body':body,'attachments':[label] if photo else []})
        archive.save(self.data,state,[])
        if photo:
            self.save_reading(dict(label,message_id='m2',index=0),PHOTO_SN)
        if swap:
            result=self.shell_profile_from('m2')
        elif first_ocr:
            result=self.shell_profile_from('m1')
        else:
            result=self.profile()
        self.assertEqual(result['inquiry']['latest_message_id'],'m2')
        self.assertIs(result['inquiry']['sn_manual'],not swap)
        if not swap:
            self.assertEqual(result['inquiry']['models'],current['profile']['sources']['serial_number']['inquiry_models'])
        if swap:
            self.assertIn('serial_number',result['profile']['product_summary'],
                          (result['inquiry'],result['profile']['ambiguous_fields'],result['image_evidence']))
        return result['profile']

    def test_text_followup_preserves_manual_correction_over_historical_serial(self):
        profile=self.manual_followup(photo=False)
        self.assertEqual(profile['product_summary']['serial_number'],MANUAL_SN)
        self.assertNotIn('serial_number',profile['ambiguous_fields'])
        source=profile['product_summary_sources']['serial_number']
        self.assertEqual((source['method'],source['message_id']),('manual','m1'))

    def test_same_model_followup_photo_conflicts_with_manual_serial(self):
        profile=self.manual_followup()
        self.assertIn('serial_number',profile['ambiguous_fields'])
        self.assertNotIn('serial_number',profile['product_summary'])
        self.assertNotIn('serial_number',profile['product_summary_sources'])

    def assert_followup_photo(self, profile):
        self.assertEqual(profile['product_summary']['serial_number'],PHOTO_SN)
        self.assertNotIn('serial_number',profile['ambiguous_fields'])
        source=profile['product_summary_sources']['serial_number']
        self.assertEqual((source['method'],source['message_id']),('attachment_format','m2'))

    def test_device_swap_accepts_new_photo_despite_manual_serial(self):
        self.assert_followup_photo(self.manual_followup(swap=True))

    def test_third_turn_after_same_model_swap_does_not_restore_manual_serial(self):
        self.assert_followup_photo(self.manual_followup(swap=True))
        self.data['turns'].append({**self.data['turns'][-1],'id':'m3','body':'When will it ship?','attachments':[]})
        mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
        result=self.shell_profile_from('m2')
        inquiry=result['inquiry']
        self.assertEqual(inquiry['latest_message_id'],'m3')
        self.assertEqual(inquiry['models'],['Shell S2'])
        self.assertIs(inquiry['sn_manual'],False)
        self.assertIn(result['profile']['product_summary'].get('serial_number'),(PHOTO_SN,None))

    def test_chinese_same_model_swap_stops_manual_edit_and_clear_on_plain_followup(self):
        store=feature_routes.store()
        for clear in (False,True):
            with self.subTest(clear=clear):
                tid='swap-clear' if clear else 'swap-edit'
                email=tid+'@example.com'
                turns=[dict(id='m1',sender=email,body='My Break X1 will not charge.')]
                view={'thread_id':tid,'turns':turns}
                inquiry=customer_inquiry.ensure(store,view,email)
                serial='BKX1f14820573619'
                for value in ([serial,''] if clear else [serial]):
                    saved=customer_profiles.manual_save(store,email,{'serial_number':value},[],
                        store.customer(email)['revision'],'operator',tid,inquiry_revision=inquiry['revision'])
                    inquiry=saved['inquiry']
                self.assertIs(inquiry['sn_manual'],True)
                profile=store.customer(email)
                self.assertEqual(profile['fields']['serial_number'],'' if clear else serial)
                self.assertEqual(profile['sources']['serial_number']['message_id'],'m1')

                turns.append(dict(id='m2',sender=email,body='这是另一台 Break X1'))
                swapped=customer_inquiry.ensure(store,view,email)
                self.assertIs(swapped['sn_manual'],False)
                self.assertEqual(swapped['topic_start_message_id'],'m2')
                turns.append(dict(id='m3',sender=email,body='Any news?'))
                followup=customer_inquiry.ensure(store,view,email)
                self.assertEqual(followup['models'],['Break X1'])
                self.assertIs(followup['sn_manual'],False)
                self.assertEqual(followup['sn_hints'],[])
                # The summary also guards against a stale manual flag from an earlier snapshot.
                for row in (followup,dict(followup,sn_manual=True)):
                    summary,ambiguous,sources=customer_inquiry.product_summary(view,email,row,profile,store.mailbox,True)
                    self.assertNotIn('serial_number',summary)
                    self.assertNotIn('serial_number',sources)
                    self.assertNotIn('serial_number',ambiguous)

    def test_plain_followup_keeps_manual_correction_of_first_photo(self):
        profile=self.manual_followup(first_ocr=True,photo=False)
        self.assertEqual(profile['product_summary']['serial_number'],MANUAL_SN)
        source=profile['product_summary_sources']['serial_number']
        self.assertEqual((source['method'],source['message_id']),('manual','m1'))
        self.assertNotIn('serial_number',profile['ambiguous_fields'])

    def test_plain_followup_keeps_manual_clear_of_first_photo(self):
        profile=self.manual_followup(first_ocr=True,photo=False,clear=True)
        self.assertNotIn('serial_number',profile['product_summary'])
        self.assertNotIn('serial_number',profile['product_summary_sources'])
        self.assertNotIn('serial_number',profile['ambiguous_fields'])
        source=profile['sources']['serial_number']
        self.assertEqual((source['method'],source['message_id']),('manual','m1'))

    def test_current_manual_clear_blocks_photo_even_with_stale_sn_manual_false(self):
        self.picture()
        view={**self.data,'attachment_readings':mail_sync.store().message_readings('t1',docs.ENGINE)}
        inquiry=dict(latest_message_id='m-t1',models=['Shell S2'],sn_manual=False)
        photo,conflict=observation(view,inquiry,{},view['turns'])
        self.assertEqual((photo['value'],conflict),(SN,False))
        source=dict(method='manual',thread_id='t1',message_id='m-t1')
        cleared={'fields':{'serial_number':''},'sources':{'serial_number':source}}
        self.assertEqual(observation(view,inquiry,cleared,view['turns']),(None,False))

    def test_manual_clear_does_not_conflict_with_later_photo(self):
        self.assert_followup_photo(self.manual_followup(clear=True))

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
