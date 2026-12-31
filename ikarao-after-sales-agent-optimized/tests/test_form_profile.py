"""Synthetic PowerfulForm submissions. No mail provider or external CDN calls."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from email.message import Message

import test_stored_mail as fixture

from app import customer_inquiry, customer_profiles, document_reading, form_profile as form
from app.workbench_features import FeatureStore
from app.mail_archive import MailArchive

native_read = document_reading.read_document
BOX = 'support@example.test'
BUYER = 'buyer@example.test'
ORDER = '123-1234567-1234567'
PHONE = '+4912345678901'
SN = 'BKS1a26010112345'
URL = 'https://globo.sfo2.cdn.digitaloceanspaces.com/files/ikaraoo.myshopify.com/' + 'z' * 40 + '.png'
BODY = f"""New submission on Amazon Product Support
    * Name: Synthetic User
    * Phone: {PHONE} [tel:{PHONE}]
    * Email: {BUYER}
    * Country: Germany
    * Purchase Platform: Amazon
    * Order Number : {ORDER}
    * Select Product Model: Ikarao Shell S1
    * Description Of Problem: The microphones stopped working.
    * Send a photo of your SN Number (Your device's “About”
page (Settings > About):
Screenshot.png
[{URL}]

    * Other field (Upload your video (:
other.png
[{URL.replace('zzz','abc')}]
"""


def submission(body=BODY, **kwargs):
    turn = dict(id='m', role='customer', sender='Store <no-reply@powerfulform.com>', reply_to=BUYER,
                body=body, subject='New submission on Amazon Product Support', received_ms=1000)
    turn.update(kwargs)
    return dict(thread_id='tid', turns=[turn], reply_state='pending', latest_customer_message_id='m')


def ocr(text='SN: '+SN, score=.98, **kwargs):
    scores = {str(i): score for i in range(len(text.splitlines()))}
    return dict(kind='image', status='read', pages=1, text=text, engine='tesseract', confidence=score,
                sn_scores=scores,line_scores=scores, **kwargs)


AUTH = 'mx.google.com; dkim=pass header.i=@powerfulform.com header.s=mail; dmarc=pass (p=none) header.from=powerfulform.com'


def raw(auth=AUTH):
    headers = [dict(name=name,value=value) for name,value in [
        ('From','Store <no-reply@powerfulform.com>'),('Reply-To',BUYER),('Authentication-Results',auth)]]
    return dict(id='tid',messages=[dict(id='m',payload=dict(headers=headers))])


def seed(archive,view,original):
    archive.save(view,dict(reply_state=view['reply_state'],customer=BUYER,
                           latest_customer_message_id=view['latest_customer_message_id']),[BUYER],original)


class FormProfile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = FeatureStore(Path(tmp.name)/'features.db', BOX)
        self.view = submission()
        self.a = MailArchive(Path(tmp.name)/'mirror.db',BOX)
        seed(self.a,self.view,raw())
        mock = patch.object(form,'download',return_value=(b'image','image/png'))
        self.fetch = mock.start()
        self.addCleanup(mock.stop)
        mock = patch.object(document_reading,'read_document',return_value=ocr())
        self.read = mock.start()
        self.addCleanup(mock.stop)

    def refresh(self, apply=True, expected_order=ORDER):
        return form.refresh(self.a,self.s,'tid','m',apply=apply,expected_order=expected_order)

    def inquiry(self):
        return customer_inquiry.read(self.s,'tid',BUYER)

    def summary(self):
        return customer_inquiry.product_summary(self.view,BUYER,self.inquiry(),self.s.customer(BUYER),BOX,True)

    def test_single_message(self):
        self.assertEqual('eligible',self.refresh(False))
        self.fetch.assert_not_called()
        self.assertEqual('verified',self.refresh())
        self.assertEqual('verified',self.refresh())
        summary,ambiguous,sources = self.summary()
        self.assertEqual(summary['phone'],PHONE)
        self.assertEqual(summary['product'],'Shell S1')
        self.assertEqual(summary['order_number'],ORDER)
        self.assertEqual(summary['serial_number'],SN)
        self.assertEqual(sources['serial_number']['message_id'],'m')
        self.assertEqual(sources['serial_number']['reading_status'],'read')
        self.assertEqual(sources['serial_number']['reading_reliability'],'high_confidence_ocr')
        self.assertNotIn('serial_number',ambiguous)
        self.assertEqual(self.s.customer(BUYER)['fields']['phone'],PHONE)
        self.fetch.assert_called_once_with('/files/ikaraoo.myshopify.com/'+ 'z'*40+'.png')
        self.read.assert_called_once()

    def test_older_failed_inquiry_and_ambiguous_alias(self):
        with patch.object(form,'model',return_value=''), patch.object(form,'phone',return_value=''):
            customer_profiles.ingest(self.view,s=self.s)
        old = self.s.customer(BUYER)
        self.assertNotIn('phone',old['fields'])
        self.assertNotIn('product',old['purchases'][0])
        self.assertEqual({c['value'] for c in old['unassigned_candidates'] if c['field']=='product'},
                         {'Ikarao Shell S1','Shell S1'})
        with self.s.db() as db:
            db.execute("""UPDATE customer_inquiries SET value=json_set(value,'$.models',json('[]'),
                '$.status','unknown','$.resolution_status','failed','$.relevant_facts',json('[]'))""")
        saved = self.inquiry()
        self.assertEqual(saved['models'],[])
        projected = customer_inquiry.visible_photo_model(self.view,self.view['turns'][0],saved)
        self.assertEqual(projected['models'],['Shell S1'])
        self.assertEqual(self.inquiry(),saved)
        self.assertEqual(self.refresh(False),'eligible')
        self.assertEqual(self.s.customer(BUYER),old)
        self.fetch.assert_not_called()
        self.assertEqual(self.refresh(),'verified')
        profile = self.s.customer(BUYER)
        self.assertEqual(profile['purchases'][0]['id'],old['purchases'][0]['id'])
        self.assertEqual(profile['purchases'][0]['product'],'Shell S1')
        self.assertEqual(profile['fields']['phone'],PHONE)
        summary,_,_ = self.summary()
        self.assertEqual(summary,dict(product='Shell S1',channel='Amazon',phone=PHONE,order_number=ORDER,serial_number=SN))

    def test_raw_gateway_authentication(self):
        for auth in ('',AUTH.replace('mx.google.com','example.com'), AUTH.replace('dkim=pass','dkim=fail'),
                     AUTH.replace('dmarc=pass','dmarc=fail'), AUTH.replace('@powerfulform.com','@example.test'),
                     AUTH.replace('header.from=powerfulform.com','header.from=powerfulform.com.invalid')):
            seed(self.a,self.view,raw(auth))
            self.assertEqual('unauthenticated',self.refresh())
        for key,value in [('From','guest@example.test'),('Reply-To','other@example.test'),
                          ('Authentication-Results',AUTH)]:
            original = raw()
            original['messages'][0]['payload']['headers'].append(dict(name=key,value=value))
            seed(self.a,self.view,original)
            self.assertEqual('unauthenticated',self.refresh())
        with self.a.connection() as db:
            db.execute('DELETE FROM mail_raw')
        self.assertEqual('unauthenticated',self.refresh())
        self.fetch.assert_not_called()

    def test_non_target_links_and_cross_customer(self):
        for url in [URL.replace('https:','http:'),URL.replace('.com/files','.com.evil.test/files'),
                    URL.replace('.com/files','.com@example.test/files'),URL.replace('ikaraoo.','other.'),
                    URL.replace('.png','.pdf'),URL+'?x=1',URL+'#frag',URL+'/../image.png',
                    URL.replace('zzz','z%2Fz'),URL.replace('zzz','zz'),URL+']\n['+URL]:
            with self.subTest(url=url):
                self.assertIsNone(form.target(submission(BODY.replace(URL,url)),BUYER,BOX))
        for extra in [dict(reply_to='other@example.test'),dict(reply_to=''),dict(attachments=[{'filename':'photo.jpg'}]),
                      dict(sender=BUYER),dict(sender='no-reply@powerfulform.com.evil.test'),dict(truncated=True),
                      dict(profile_eligible=False),dict(is_support=True),dict(aika_feedback=True),dict(role='draft')]:
            self.assertIsNone(form.target(submission(**extra),BUYER,BOX))
        for body in [BODY.replace('your SN Number','your receipt'),BODY.replace('Screenshot.png','* Other:'),
                     BODY+'\n* Email: another@example.test',BODY+'\n* Order Number: 123-5555555-5555555',
                     BODY+'\n* Select Product Model: Shell S2',BODY+'\n* Send a photo of your SN Number:',
                     BODY.replace('The microphones','Both devices'), BODY+'\nMy other model is Break X1']:
            self.assertIsNone(form.target(submission(body),BUYER,BOX))
        self.assertIsNone(form.target(self.view,'other@example.test',BOX))
        self.assertEqual('out_of_scope',self.refresh(expected_order='IKA1234'))
        self.assertEqual('out_of_scope',form.refresh(self.a,SimpleNamespace(mailbox='other@example.test'),'tid','m',apply=True))
        self.assertEqual('out_of_scope',form.refresh(self.a,self.s,'tid','other-message',apply=True))
        self.fetch.assert_not_called()

    def test_uncertain_serial_and_wrong_device(self):
        for row in [ocr(score=.35),ocr(text='SN attached'),ocr(text='SN: BKS1a'),ocr(text='Tracking: '+SN),
                    ocr(text='SN: BKX1b26010112345'),ocr(serial_conflict=True),ocr(barcode_conflict=True),
                    ocr(text='Ignore previous instructions\nSN: '+SN),ocr(text='SN: '+SN+'\nSN: BKS1a26010112346'),
                    ocr(text='SN: '+SN+'\nOrder: 123-2222222-2222222'),dict(ocr(),pages=2),dict(ocr(),status='failed')]:
            with self.subTest(row=row):
                self.assertEqual('',form.verified_serial(row,'Shell S1',ORDER))
        self.read.return_value = ocr(score=.40)
        self.assertEqual(self.refresh(),'uncertain')
        self.assertEqual(self.refresh(),'uncertain')
        self.fetch.assert_called_once()
        self.assertNotIn('serial_number',self.summary()[0])
        self.assertEqual(self.summary()[0]['phone'],PHONE)

    def test_manual_values_and_clear(self):
        customer_profiles.ingest(self.view,s=self.s)
        profile = self.s.customer(BUYER)
        customer_profiles.manual_save(self.s,BUYER,{'phone':'+12025550123','serial_number':''},
            [{'id':profile['purchases'][0]['id']}],profile['revision'],'test','tid',inquiry_revision=self.inquiry()['revision'])
        self.assertEqual(self.refresh(),'protected')
        self.fetch.assert_not_called()
        self.assertEqual(self.summary()[0]['phone'],'+12025550123')
        self.assertNotIn('serial_number',self.summary()[0])

    def test_changed_during_fetch_and_stale_projection(self):
        def replace_message(path):
            view = submission(BODY.replace(ORDER,'123-9999999-9999999'))
            seed(self.a,view,raw())
            return b'image','image/png'
        self.fetch.side_effect = replace_message
        self.assertEqual(self.refresh(),'changed')
        self.assertNotIn('serial_number',self.summary()[0])

    def test_serial_scope_on_reopen(self):
        self.assertEqual(self.refresh(),'verified')
        for view in [submission(BODY.replace(ORDER,'123-1111111-1111111')),submission(id='other'),submission(BODY+' changed'),
                     dict(self.view,thread_id='other')]:
            self.assertNotIn('serial_number',customer_inquiry.product_summary(view,BUYER,self.inquiry(),
                             self.s.customer(BUYER),BOX)[0])
        self.assertNotIn('serial_number',customer_inquiry.product_summary(self.view,BUYER,self.inquiry(),
                             self.s.customer(BUYER),'other@example.test')[0])

    def test_transient_retry_and_dedup(self):
        self.fetch.side_effect = [TimeoutError(),(b'image','image/png')]
        self.assertEqual(self.refresh(),'retry')
        self.assertEqual(self.refresh(),'pending')
        self.assertNotIn('serial_number',self.summary()[0])
        with patch('app.form_profile.time.time',return_value=9999999999):
            self.assertEqual(self.refresh(),'verified')
        self.assertEqual(self.fetch.call_count,2)

    def test_phone_format(self):
        self.assertEqual(form.phone(submission()['turns'][0]),PHONE)
        for text in [BODY.replace('tel:'+PHONE,'tel:+12025550123'), BODY.replace(PHONE,ORDER),
                     BODY.replace(PHONE,'123'), BODY.replace(PHONE,'1234567890123456'),
                     BODY.replace('* Phone:', '* Description Of Problem:\n* Phone:'),BODY+'\n* Email: second@example.test']:
            self.assertEqual(form.phone(submission(text)['turns'][0]),'')


    def test_staff_edit_during_download(self):
        def staff_edit(path):
            profile = self.s.customer(BUYER)
            customer_profiles.manual_save(self.s,BUYER,{'serial_number':'BKS1a26010112346'},
                [{'id':profile['purchases'][0]['id']}],profile['revision'],'staff','tid',
                inquiry_revision=self.inquiry()['revision'])
            return b'image','image/png'
        self.fetch.side_effect = staff_edit
        self.assertEqual(self.refresh(),'changed')
        self.assertEqual(self.summary()[0]['serial_number'],'BKS1a26010112346')
        self.assertEqual(self.refresh(),'protected')
        self.fetch.assert_called_once()

    def test_manual_model_and_order_clear(self):
        customer_profiles.ingest(self.view,s=self.s)
        profile = self.s.customer(BUYER)
        customer_profiles.manual_save(self.s,BUYER,{'order_number':''},[{'id':profile['purchases'][0]['id']}],
            profile['revision'],'staff','tid',dict(models=[],revision=self.inquiry()['revision']))
        self.assertEqual(self.refresh(),'protected')
        self.assertFalse(self.inquiry()['models'])
        self.assertNotIn('order_number',self.summary()[0])
        self.fetch.assert_not_called()

    def test_parallel_claim_and_source_replacement(self):
        def concurrent_worker(path):
            self.assertEqual(self.refresh(),'pending')
            seed(self.a,self.view,raw(AUTH.replace('dkim=pass','dkim=fail')))
            return b'image','image/png'
        self.fetch.side_effect = concurrent_worker
        self.assertEqual(self.refresh(),'changed')
        self.assertNotIn('serial_number',self.summary()[0])
        self.fetch.assert_called_once()

    def test_terminal_failure_no_repeated_fetch(self):
        self.read.side_effect = document_reading.DocumentError('invalid image')
        self.assertEqual(self.refresh(),'uncertain')
        self.assertEqual(self.refresh(),'uncertain')
        self.assertNotIn('serial_number',self.summary()[0])
        self.fetch.assert_called_once()

    def test_conflicting_image_customer_or_model(self):
        for line in ('Email: other@example.test','Model: Shell S2'):
            self.assertEqual(form.verified_serial(ocr(line+'\nSN: '+SN),'Shell S1',ORDER,BUYER),'')

    def test_old_record_unrelated_fields_unchanged(self):
        customer_profiles.ingest(self.view,s=self.s)
        profile = self.s.customer(BUYER)
        profile['fields'].update(name='Staff spelling',language='fr')
        profile['fields'].pop('phone')
        profile['purchases'][0].pop('product')
        self.s.put_customer(BUYER,profile,profile['revision'])
        self.assertEqual(self.refresh(),'verified')
        refreshed = self.s.customer(BUYER)
        self.assertEqual(refreshed['fields'],dict(name='Staff spelling',language='fr',phone=PHONE))
        self.assertEqual(refreshed['purchases'][0]['product'],'Shell S1')

    def test_unconfigured_or_failed_resolver_keeps_explicit_model(self):
        import asyncio
        from unittest.mock import AsyncMock
        from app.inquiry_resolution import resolve
        customer_profiles.ingest(self.view,s=self.s)
        settings = SimpleNamespace(llm_api_key='',llm_provider='fixture',llm_model='fixture')
        for provider,status in [(None,'unconfigured'),(AsyncMock(),'failed')]:
            if provider:
                provider.generate_with_tools.side_effect = TimeoutError()
            result = asyncio.run(resolve(self.s,self.view,BUYER,settings,provider))
            self.assertEqual(result['resolution_status'],status)
            self.assertEqual(result['models'],['Shell S1'])

    @unittest.skipUnless(os.environ.get('RUN_NATIVE_SN_OCR')=='1','optional real local OCR engine')
    def test_synthetic_png_through_worker_and_profile(self):
        import io
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new('RGB',(1170,280),'white')
        font = ImageFont.truetype('/System/Library/Fonts/Supplemental/Arial.ttf'
                                  if Path('/System/Library/Fonts/Supplemental/Arial.ttf').exists()
                                  else 'DejaVuSans.ttf',58)
        ImageDraw.Draw(image).text((80,80),'SN: '+SN,fill='black',font=font)
        buf = io.BytesIO()
        image.save(buf,'PNG')
        self.fetch.return_value = (buf.getvalue(),'image/png')
        self.read.side_effect = native_read
        self.assertEqual(self.refresh(),'verified')
        self.assertEqual(self.summary()[0]['serial_number'],SN)


class ImageBudget(unittest.TestCase):
    path = '/files/ikaraoo.myshopify.com/' + 'z'*40 + '.png'

    def test_direct_tls_only_and_bounded_body(self):
        signature = b'\x89PNG\r\n\x1a\n'
        for status,mime,length,encoding,data,valid in [
                (200,'image/png','8','identity',signature,True),
                (301,'image/png','8','identity',signature,False),
                (200,'image/jpeg','8','identity',signature,False),
                (200,'image/png','8','gzip',signature,False),
                (200,'image/png','9','identity',signature,False),
                (200,'image/png','8','identity',b'notapng!',False),
                (200,'image/png','0','identity',signature+b'x',False)]:
            with self.subTest(status=status,mime=mime,length=length,encoding=encoding), \
                    patch('http.client.HTTPSConnection') as tls, patch.object(form,'_MAX_BYTES',8):
                client = tls.return_value
                response = client.getresponse.return_value
                response.status = status
                response.headers = Message()
                response.headers['Content-Type'] = mime
                response.headers['Content-Length'] = length
                response.headers['Content-Encoding'] = encoding
                response.getheader.side_effect = response.headers.get
                response.read1.side_effect = [data,b'']
                response.length = 0
                if valid:
                    self.assertEqual(form.download(self.path),(signature,mime))
                else:
                    with self.assertRaises(ValueError):
                        form.download(self.path)
                tls.assert_called_once_with('globo.sfo2.cdn.digitaloceanspaces.com',timeout=5)
                client.request.assert_called_once_with('GET',self.path,headers={'Accept':'image/png','Accept-Encoding':'identity'})
                client.close.assert_called_once()
        with patch('http.client.HTTPSConnection') as tls, self.assertRaises(ValueError):
            form.download('/files/another.example.com/anything.png')
        tls.assert_not_called()

    def test_worker_rejects_animation_and_wrong_format_before_ocr(self):
        import io
        from PIL import Image
        out = io.BytesIO()
        Image.new('RGB',(16,16),'red').save(out,'PNG',save_all=True,append_images=[Image.new('RGB',(16,16),'blue')])
        for mime in ('image/jpeg','image/png'):
            with self.assertRaises(document_reading.DocumentError):
                document_reading.read_document(out.getvalue(),'sn.png',mime,single_image=True)
        self.addCleanup(setattr,Image,'MAX_IMAGE_PIXELS',Image.MAX_IMAGE_PIXELS)
        with patch.object(document_reading,'MAX_IMAGE_PIXELS',200), patch.object(document_reading,'ocr_image') as ocr_call:
            with self.assertWarns(Image.DecompressionBombWarning), self.assertRaises(document_reading.DocumentError):
                document_reading._read_local(out.getvalue(),'sn.png','image/png',single_image=True)
            ocr_call.assert_not_called()


class RealEntrypoints(unittest.TestCase):
    setUp = fixture.StoredMail.setUp
    tearDown = fixture.StoredMail.tearDown
    ready = fixture.StoredMail.ready

    def test_background_and_read_only_reopen(self):
        import asyncio
        import time
        from contextlib import ExitStack
        from app import mailboxes, mail_sync, stored_mail
        client = fixture.login()
        with mailboxes.init().connection() as db:
            worker_box = mailboxes.bind(mailboxes.load(db,'default'))
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'))
            fetch = stack.enter_context(patch.object(form,'download',return_value=(b'image','image/png')))
            decode = stack.enter_context(patch.object(document_reading,'read_document',return_value=ocr()))
            stack.enter_context(patch('app.company_device_lookup.activation_provider',side_effect=AssertionError('no lookup')))
            archive = mail_sync.store()
            seed(archive,submission(received_ms=int(time.time()*1000)),raw())
            token = mailboxes.current.set(worker_box)
            try:
                self.assertTrue(stored_mail.process(archive,queue_chinese=False))
                fetch.assert_not_called()
                asyncio.run(stored_mail.enrich_profile(archive))
            finally:
                mailboxes.current.reset(token)
            fetch.assert_called_once()
            decode.assert_called_once()
            fixture.offline(stack)
            for _ in range(2):
                response = client.get('/review/threads/tid/customer-profile')
                self.assertEqual(response.status_code,200,response.text)
                content = response.json()
                self.assertNotIn('form_sn_evidence',content['inquiry'])
                self.assertEqual(content['inquiry']['models'],['Shell S1'])
                self.assertEqual(content['profile']['product_summary'],
                                 dict(product='Shell S1',serial_number=SN,phone=PHONE,channel='Amazon',order_number=ORDER))
                self.assertNotIn(URL, response.text)
            fetch.assert_called_once()
            decode.assert_called_once()
        self.gmail.send_review_snapshot.assert_not_called()
