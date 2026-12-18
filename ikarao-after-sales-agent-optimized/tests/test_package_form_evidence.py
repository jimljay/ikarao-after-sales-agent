"""Synthetic customer-profile regressions, independent of image and mail providers."""
import os
import unittest
from unittest.mock import patch

import test_api
import test_photo_serial
from app import document_reading as docs
from app import image_evidence, mail_sync, paddle_evidence
from app.customer_profiles import merge_customer
from app.feature_routes import store
from app.workbench_features import extract_candidates


def reading(text, layout):
    with patch.dict(os.environ, PADDLE_LOCAL_PAIR='1'), patch.object(
            paddle_evidence, 'infer', return_value={'text':text, 'layout':layout}):
        row = paddle_evidence.combine(b'synthetic', {})
    return image_evidence.local(row)


def form(platform):
    body = 'Order Number: IKA7842\nPackage arrived damaged.'
    if platform:
        body = 'Purchase Platform: '+platform+'\n'+body
    return extract_candidates({'thread_id':'form','subject':'Amazon Product Support','turns':[
        {'id':'synthetic-message','body':body,'subject':'Amazon Product Support'}]})


class PackageAndForm(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_photo_serial.SerialPhoto.setUp
    tearDown = test_photo_serial.SerialPhoto.tearDown
    fixture = test_photo_serial.SerialPhoto.fixture
    profile = test_photo_serial.SerialPhoto.profile

    def test_isolated_catalog_model_is_available_on_reopening_without_serial(self):
        file = self.fixture(text='The package I received is damaged. See the photo.')
        row = reading([('Shell S2',.87)], [('Package contents',None)])
        mail_sync.store().save_message_reading('t1',docs.ENGINE,{
            **file, **row,'image_engine':docs.IMAGE_ENGINE})
        for _ in range(2):
            result = self.profile()
            self.assertEqual(result['inquiry']['models'], ['Shell S2'])
            self.assertEqual(result['profile']['product_summary']['product'], 'Shell S2')
            self.assertNotIn('serial_number', result['profile']['product_summary'])
            self.assertNotIn('channel', result['profile']['product_summary'])
        self.gmail.send_review_snapshot.assert_not_called()

    def test_weak_partial_or_compatibility_description_does_not_promote_product(self):
        for text,score in [('Break X2',.6),('Compatible with Shell S2',.96),('Shell S3 Pro',.96)]:
            with self.subTest(text=text):
                row = reading([(text,score)], [])
                self.assertFalse(any(f['field']=='product' for f in row['image_evidence']['facts']))

    def test_accessory_caption_or_competing_model_stays_unconfirmed(self):
        for text, layout in [
            ([('Compatible with:',.94), ('Shell S2',.93)], []),
            ([('Shell S2',.87)], [('Shell S1',None)])]:
            with self.subTest(text=text):
                facts = reading(text,layout)['image_evidence']['facts']
                self.assertFalse(any(f['field']=='product' for f in facts))

    def test_form_name_and_order_are_independent_of_purchase_platform(self):
        for platform in ('Amazon','Ikarao Store',''):
            self.assertEqual([c['value'] for c in form(platform) if c['field']=='channel'],
                             [platform] if platform else [])

    def test_profile_only_projects_supported_purchase_channels(self):
        for i,(purchase,want) in enumerate([
            ('Ikarao Store','Shopify'),('Ikarao Store on Amazon','Amazon'),('Ikarao',''),('线下','线下'),
            ('沃尔玛','Walmart'),('亚马逊','Amazon'),('Indiegogo','')]):
            tid='channel'+str(i)
            self.fixture(tid,'Amazon Product Support form.\nPurchase Platform: '+purchase+
                         '\nOrder Number: IKA7842\nMy package arrived damaged.')
            profile=self.profile(tid)['profile']
            self.assertEqual(profile['product_summary'].get('channel',''),want,purchase)
            if want:
                self.assertEqual(profile['product_summary_sources']['channel']['raw_value'],
                                 'Amazon' if purchase=='Ikarao Store on Amazon' else purchase)

    def test_web_purchase_requires_real_host_and_definite_statement(self):
        for body,want in [
                ('I am unsure whether I bought it from Walmart or Amazon.',''),
                ('Purchased it on Amazon or Walmart.',''),
                ('I bought it from https://www.ikarao.com.','Shopify'),
                ('I ordered my unit from https://ikarao.com/products/example.','Shopify'),
                ('I bought it from https://www.ikarao.com.other.test.',''),
                ('I bought it from ikarao.com.other.test.',''),
                ('I bought it from https://ikarao.com@other.test.',''),
                ('See https://www.ikarao.com for instructions.',''),
                ('Not sure about the cable. I purchased my machine from Walmart.','Walmart')]:
            from app.purchase_channels import categories
            with self.subTest(body=body):
                rows=extract_candidates({'thread_id':'x','turns':[{'id':'m','body':body}]})
                self.assertEqual(categories(*(r['value'] for r in rows if r['field']=='channel')),want)

    def test_order_evidence_combines_and_deduplicates(self):
        self.fixture(text='My package arrived damaged.\nOrder Number: IKA7842\n'
                     'Purchase Platform: 独立站\nPurchase Platform: Shopify\nPurchase Platform: Walmart')
        value=self.profile()['profile']
        self.assertEqual(value['product_summary']['channel'],'Shopify、Walmart')
        self.assertEqual({c['value'] for c in value['product_summary_sources']['channel']['channel_evidence']},
                         {'独立站','Shopify','Walmart'})

    def test_receipt_needs_explicit_channel_and_same_order(self):
        from app import purchase_channels
        for raw,expected in [('Walmart','Walmart'),('Ikarao Store','Shopify'),('线下','线下'),('Ikarao','')]:
            row=image_evidence.local({'status':'read','confidence':.96,'kind':'image',
                'text':'Order number: IKA7842\nPurchase Platform: '+raw})
            observed=[f['value'] for f in row['image_evidence']['facts'] if f['field']=='channel']
            self.assertEqual(purchase_channels.categories(*observed),expected)
        paddle=reading([('Purchase Platform: Walmart',.97)],[('Purchase Platform: Walmart',None)])
        self.assertIn('Walmart',[f['value'] for f in paddle['image_evidence']['facts'] if f['field']=='channel'])
        row=image_evidence.local({'status':'read','confidence':.96,'kind':'image',
            'text':'Order number: IKA7842\nPurchase Platform: Walmart'})
        view={'thread_id':'a','attachment_readings':[{**row,'message_id':'b','index':0}]}
        for order,expected in [('IKA7842','Shopify、Walmart'),('IKA9088','')]:
            summary={'channel':'Shopify','order_number':order}
            sources={'channel':{'method':'customer_mail','thread_id':'a','message_id':'b'}}
            ambiguous=[]
            image_evidence.supplement(view,{'latest_message_id':'b'}, {},summary,ambiguous,sources)
            purchase_channels.project(summary,sources,ambiguous,[],{'latest_message_id':'b'},view)
            self.assertEqual(summary.get('channel',''),expected)

    def test_same_message_repairs_truncated_purchase_channel_once(self):
        s = store()
        candidates = form('Ikarao Store')
        old = [dict(c,value='Ikarao') if c['field']=='channel' else c for c in candidates]
        email = 'buyer@example.test'
        merge_customer(s,email,old,'form')
        merge_customer(s,email,candidates,'form')
        self.assertEqual(s.customer(email)['purchases'][0]['channel'],'Ikarao Store')
        self.assertFalse(merge_customer(s,email,candidates,'form'))
