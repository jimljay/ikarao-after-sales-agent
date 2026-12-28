"""Real stored profile and open-activation routes using synthetic archived evidence."""
from contextlib import ExitStack
import hashlib
import json
import os
import unittest
from unittest.mock import patch

from app import company_device_lookup as devices, document_reading, feature_routes, mail_sync, stored_mail
from test_stored_mail import login, message, offline
import test_workbench

S2='BKS2a25120801856'
S3='BKS3b25120800024'
OTHER='BKS2a25120801857'
EMAIL='guest@example.test'
WHEN='2026-06-01 08:22:33'
PHOTO={'filename':'label.jpg','mime_type':'image/jpeg'}


class SerialContinuity(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def fixtures(self):
        self.client=login()
        stack=self.enterContext(ExitStack())
        stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',
            COMPANY_SN_LOOKUP_CONFIG=json.dumps({'environment':'production','url':devices.PRODUCTION_URL,
                                                 'mailbox_ids':['default']}),
            COMPANY_SN_PRODUCTION_AUTHORIZATION='synthetic-only'))
        self.fetch=stack.enter_context(patch.object(devices,'fetch',side_effect=AssertionError('unexpected device request')))
        offline(stack)
        self.archive=mail_sync.store()
        self.profiles=feature_routes.store()

    def seed(self,thread,older,current,*,photo='',subject='',extra=None,state='pending',models=None,newest_photo=False):
        first=message('older',older,1)
        first['subject']=subject
        if photo:
            first['attachments']=[PHOTO]
        last=message('current',current)
        if newest_photo:
            last['attachments']=[PHOTO]
        turns=[first]+([extra] if extra else [])+[last]
        self.archive.save({'thread_id':thread,'subject':'Synthetic','turns':turns},
                          {'reply_state':state,'latest_customer_message_id':'current','customer':EMAIL},[EMAIL])
        if photo:
            self.archive.save_message_reading(thread,document_reading.ENGINE,{**PHOTO,'message_id':'older','index':0,
                'status':'read','engine':'tesseract','kind':'image','confidence':.98,'text':'SN: '+photo})
        if state=='pending':
            stored_mail.prepare_profile(self.archive,thread)
        with self.profiles.db() as db:
            from app.customer_inquiry import initialize
            item=db.execute('SELECT value FROM customer_inquiries WHERE mailbox=? AND thread_id=? AND email=?',
                            (self.profiles.mailbox,thread,EMAIL)).fetchone() if state=='pending' else None
            inquiry=json.loads(item[0]) if item else {}
            inquiry.update(latest_message_id='current',models=models or [],relevant_facts=[],manual=False,
                           source_message_ids=[],topic_start_message_id='current',resolution_status='resolved')
        initialize(self.profiles)
        with self.profiles.db() as db:
            db.execute('INSERT OR REPLACE INTO customer_inquiries VALUES (?,?,?,?,?)',
                       (self.profiles.mailbox,thread,EMAIL,json.dumps(inquiry),1))

    def snapshot(self,thread,serial,*,message_id='current',mailbox=None):
        cfg,_,authority=devices.activation_access()
        scope=hashlib.sha256(authority.encode()).hexdigest()
        key=devices.binding_key('activation-only-scoped-v4',scope,cfg,'default',mailbox or self.profiles.mailbox,
                                thread,EMAIL,message_id,serial)
        with self.profiles.db() as db:
            devices.save_activation_snapshot(db,key,'fixture',json.dumps(devices.result('found',first_activated_at=WHEN)))

    def profile(self,thread):
        result=self.client.get('/review/threads/'+thread+'/customer-profile')
        self.assertEqual(result.status_code,200,result.text)
        return result.json()

    def activation(self,thread):
        result=self.client.post('/review/threads/'+thread+'/activation-status',
                                json={'message_id':'current','open_id':'f'*32})
        self.assertEqual(result.status_code,200,result.text)
        return result.json()

    def test_same_case_photo_and_body_survive_empty_consultation_facts(self):
        self.fixtures()
        self.seed('bound','My Shell S2 charging cord sparked. Serial Number: '+S2,
                  'Thank you, you too!',photo=S2,models=['Shell S2'])
        self.snapshot('bound',S2)
        result=self.profile('bound')
        self.assertEqual(result['profile']['product_summary']['serial_number'],S2)
        self.assertEqual(result['profile']['product_summary_sources']['serial_number']['message_id'],'older')
        self.assertEqual(result['activation']['first_activated_at'],WHEN)
        self.fetch.assert_not_called()

    def test_subject_snapshot_restores_only_its_own_positive_binding(self):
        self.fixtures()
        for name in ('same','other-mail','other-box','no-saved'):
            self.seed(name,'My device stopped working.','That is great, thank you very much.',
                      subject='My speaker '+S3)
        self.snapshot('same',S3)
        self.snapshot('other-mail',S3,message_id='older')
        self.snapshot('other-box',S3,mailbox='other@example.test')
        for name in ('other-mail','other-box','no-saved'):
            self.assertFalse(self.profile(name)['activation'].get('first_activated_at'))
            self.assertFalse(self.activation(name)['waiting'])
        result=self.profile('same')
        self.assertEqual(result['profile']['product_summary_sources']['serial_number']['method'],'stored_activation_binding')
        self.assertEqual(result['profile']['product_summary']['serial_number'],S3)
        self.assertEqual(result['activation']['first_activated_at'],WHEN)
        window=self.activation('same')
        self.assertFalse(window['waiting'])
        self.assertEqual(window['activation']['first_activated_at'],WHEN)
        self.fetch.assert_not_called()

    def test_multiline_thanks_preserves_subject_binding_only_when_same_device(self):
        self.fixtures()
        greeting='Alex,    I am so happy, thank you, thank you for all your help.\n\nHappy holidays 😊'
        for name,support_body in (
                ('offer','If repair fails, we could arrange a replacement device.'),
                ('arranged','We have arranged a replacement device. Here is the expected ship date.'),
                ('no-snapshot','We have arranged a replacement device. Here is the expected ship date.'),
                ('shipped','We arranged a replacement device. The replacement has been shipped.')):
            support={**message('support',support_body,.5),'is_support':True,'sender':'support@ikarao.com'}
            self.seed(name,'My speaker will not power on.',greeting,subject='My speaker '+S3,extra=support)
            if name!='no-snapshot':
                self.snapshot(name,S3)
        for name in ('offer','arranged'):
            unchanged=self.profile(name)
            self.assertEqual(unchanged['profile']['product_summary']['serial_number'],S3)
            self.assertEqual(unchanged['activation']['first_activated_at'],WHEN)
            self.assertEqual(self.activation(name)['activation']['first_activated_at'],WHEN)
        for name in ('no-snapshot','shipped'):
            self.assertFalse(self.profile(name)['profile']['product_summary'].get('serial_number'))
            self.assertFalse(self.activation(name)['waiting'])
        self.fetch.assert_not_called()

    def test_acknowledgment_cannot_bridge_conflicts_swaps_or_manual_clear(self):
        self.fixtures()
        for name,extra,photo in (
            ('different-photo',None,OTHER),('new-device',message('new','This is a different speaker.',.5),S2),
            ('mixed-sender',{**message('other','I am handling another case.',.5),'sender':'other@example.test'},S2),
        ):
            self.seed(name,'Serial Number: '+S2,'Thank you, you too!',photo=photo,extra=extra)
            self.snapshot(name,S2)
            self.assertFalse(self.profile(name)['profile']['product_summary'].get('serial_number'))
        self.seed('clear','My speaker stopped working.','That is great, thank you very much.',subject='My speaker '+S3)
        self.snapshot('clear',S3)
        from app import customer_inquiry, customer_profiles
        inquiry=customer_inquiry.read(self.profiles,'clear',EMAIL)
        customer_profiles.manual_save(self.profiles,EMAIL,{'serial_number':''},[],self.profiles.customer(EMAIL)['revision'],
                                      'fixture','clear',inquiry_revision=inquiry['revision'])
        self.assertFalse(self.profile('clear')['profile']['product_summary'].get('serial_number'))
        self.assertFalse(self.activation('clear')['waiting'])
        self.fetch.assert_not_called()

    def test_repair_replied_archived_photo_from_local_original_only(self):
        self.fixtures()
        self.seed('package','My speaker stopped working.','The box label is attached.',state='replied',newest_photo=True)
        self.archive.save_message_reading('package',document_reading.ENGINE,{**PHOTO,'message_id':'current',
            'index':0,'status':'read','engine':'tesseract','kind':'image','text':'SN/ BKS2a2512080',
            'barcode_conflict':True})
        repair='/review/threads/package/retry-attachments'
        arguments={'confirmed':True,'cache_only':True,'message_id':'current','index':0}
        with patch('app.review_attachments.local_attachment',return_value=None):
            self.assertEqual(self.client.post(repair,json=arguments).status_code,409)
        with patch('app.review_attachments.local_attachment',return_value={**PHOTO,'data':b'synthetic image'}), \
             patch.object(document_reading,'read_document',return_value={
                 'status':'read','engine':'tesseract','text':'Model: Shell S2\nSN/ '+S2,
                 'kind':'image','confidence':.99}):
            repaired=self.client.post(repair,json=arguments)
            self.assertEqual(repaired.status_code,200,repaired.text)
        result=self.profile('package')
        self.assertEqual(result['profile']['product_summary']['serial_number'],S2)
        self.assertEqual(result['profile']['product_summary']['product'],'Shell S2')
        self.assertEqual(self.archive.get('package',include_state=True)['reply_state'],'replied')
        self.fetch.assert_not_called()
