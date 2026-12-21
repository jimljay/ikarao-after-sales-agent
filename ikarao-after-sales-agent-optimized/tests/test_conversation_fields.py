"""Scoped product details from customer-authored text and verified document readings."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from app import customer_inquiry,customer_profiles,image_evidence,inquiry_resolution,purchase_channels
from app.workbench_features import FeatureStore,extract_candidates


class ConversationFields(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=FeatureStore(Path(tmp.name)/'test.db','support@example.test')
        self.buyer='sample@example.test'
        self.view={'thread_id':'current','turns':[]}

    def add(self,body,sender=None):
        self.view['turns'].append(dict(id=str(len(self.view['turns'])),body=body,sender=sender or self.buyer))

    def summary(self,models=('Break X1',),source_ids=()):
        inquiry={'models':list(models),'source_message_ids':list(source_ids),'relevant_facts':[],
                 'latest_message_id':self.view['turns'][-1]['id']}
        return customer_inquiry.product_summary(self.view,self.buyer,inquiry,self.store.customer(self.buyer),self.store.mailbox,True)

    async def test_campaign_misspelling_old_snapshot_and_reopen(self):
        self.add('My Break X1 shuts down.')
        self.add('I purchased it during the indigogo campaign as the 8th backer.')
        self.view['attachment_readings']=[dict(message_id='1',status='read',engine='tesseract',confidence=.96,
                filename='label.jpg',text='SN: BKX019876543210002')]
        customer_profiles.ingest_enriched(self.view,self.store)
        # A cached selection can omit the channel even when a recognized SN is present.
        self.assertEqual(self.summary()[0],dict(product='Break X1',serial_number='BKX019876543210002'))
        p=types.SimpleNamespace(generate_with_tools=AsyncMock(return_value=types.SimpleNamespace(raw_text=json.dumps(
            dict(models=[dict(message_id='0',name='Break X1')],reason='same device',issue='power',fact_ids=[])))))
        settings=types.SimpleNamespace(llm_api_key='mock',llm_model='offline',llm_provider='test')
        for _ in range(2):
            customer_profiles.ingest_enriched(self.view,self.store)
            inquiry=await inquiry_resolution.resolve(self.store,self.view,self.buyer,settings,p)
            summary,amb,sources=customer_inquiry.product_summary(self.view,self.buyer,inquiry,
                self.store.customer(self.buyer),self.store.mailbox,True)
            self.assertNotIn('channel',summary)
            self.assertNotIn('channel',sources)
            self.assertFalse(amb)
            self.assertNotIn('order_number',summary)
            self.assertNotIn('phone',summary)
        p.generate_with_tools.assert_awaited_once()
        self.assertIn('Indiegogo',p.generate_with_tools.call_args.kwargs['user_prompt'])

    def test_explicit_platform_only_and_id_boundaries(self):
        for body in ('Backed it on Indiegogo','I bought the Break X1 through INDIGOGO.',
                     'Purchase Platform: Indiegogo','I was a backer of the Indiegogo campaign.'):
            with self.subTest(body=body):
                self.assertEqual([a['value'] for a in extract_candidates({'turns':[{'body':body}]}) if a['field']=='channel'],['Indiegogo'])
        for body in ('I saw an Indiegogo campaign.', 'Can I buy on Indiegogo?', 'I never purchased on Amazon.',
                     'My friend purchased it on Indiegogo.', 'Should I purchase it on Amazon?',
                     'Could I purchase on Indiegogo?', 'I might purchase it on Amazon.',
                     'SN: IKA123456','Tracking number: IKA777777','4th backer','Merchant phone: +1 555 111 2222',
                     'Amazon support\nPhone: +1 555 111 2222','Indiegogo backer #123456'):
            with self.subTest(body=body):
                self.assertFalse([a for a in extract_candidates({'turns':[{'body':body}]}) if a['field'] in ('order_number','channel','phone')])

    def test_history_scope_manual_alias_and_clear(self):
        self.add('My Shell S2 purchased on Amazon. Order IKA11111','other@example.test')
        self.add('My Break X1 purchased on Indiegogo. Order IKA22222\nMy phone number is +1 555 101 0101')
        self.add('It still shuts down.')
        self.assertEqual(self.summary(source_ids=['1'])[0],dict(product='Break X1',order_number='IKA22222',phone='+1 555 101 0101'))
        self.assertNotIn('channel',self.summary(models=['Shell S2'],source_ids=['1'])[0])
        current=customer_inquiry.ensure(self.store,self.view,self.buyer)
        customer_profiles.manual_save(self.store,self.buyer,{'channel':'','order_number':'CUSTOM','phone':''},[],
            0,'test','current',inquiry_revision=current['revision'])
        customer_profiles.ingest(self.view,s=self.store)
        self.assertEqual(self.summary(models=['Ikarao Break X1'],source_ids=['1'])[0],
                         {'product':'Ikarao Break X1','order_number':'CUSTOM'})

    def test_credible_receipt_only_and_no_merchant_contact(self):
        self.add('My Break X1 is faulty.\n\nBest regards,\nPhone: +1 555 999 9999')
        row={'message_id':'0','engine':'pdf-text','status':'read','filename':'invoice.pdf',
             'text':'Purchase platform: Amazon\nOrder IKA45678\nPhone: +1 555 222 3333'}
        for override in ({'thread_id':'elsewhere'},{'message_id':'other'},{'status':'failed'},{'engine':'ocr','confidence':.3}):
            self.view['attachment_readings']=[{**row,**override}]
            self.assertEqual(self.summary()[0],{'product':'Break X1'})
        self.view['attachment_readings']=[row]
        self.assertEqual(self.summary()[0],dict(product='Break X1',channel='Amazon',order_number='IKA45678'))
        customer_profiles.ingest_enriched(self.view,self.store)
        self.assertNotIn('phone',self.summary()[0])

    def test_mismatched_attachment_and_customer_phone_in_second_sentence(self):
        self.add('I bought my Break X1 on Amazon. My phone: +1 555 123 4545')
        self.view['attachment_readings']=[dict(message_id='0',status='read',engine='pdf-text',
                filename='other.pdf',text='Product: Shell S2\nOrder IKA44444\nStore phone: +1 555 900 9000')]
        summary=self.summary()[0]
        self.assertEqual(summary['phone'],'+1 555 123 4545')
        self.assertEqual(summary['channel'],'Amazon')
        self.assertNotIn('order_number',summary)

    def test_amazon_label_requires_adjacent_order_and_keeps_its_own_id(self):
        order='123-1234567-7654321'
        def channels(body):
            return [(c['value'],c.get('purchase_order')) for c in extract_candidates(
                {'turns':[{'id':'m','body':body}]}) if c['field']=='channel']
        for label in ('Amazon Order # ', 'AMAZON ORDER#', 'amazon.com order number: ',
                      'Amazon Order No. ', 'Amazon Order ID is ', 'Amazon Order #\n'):
            with self.subTest(label=label):
                self.assertEqual(channels('My '+label+order),[('Amazon',order)])
        self.assertEqual(channels('Order IKA778899\nAmazon Order # '+order),[('Amazon',order)])
        for prefix in ('', 'Order # ', 'Amazon has a sale. Order # ', 'I saw it on Amazon.\n',
                       'Amazon Order # unknown. My order is ', 'Not my Amazon Order # ',
                       "My friend's Amazon Order # ", 'Example: Amazon Order # '):
            with self.subTest(prefix=prefix):
                self.assertEqual(channels(prefix+order),[])
        self.assertEqual(channels('Amazon Order # pending'),[])

    def test_manual_order_correction_drops_only_mismatched_automatic_channel(self):
        order = '123-1234567-7654321'
        self.add('My Break X1 is defective. Amazon Order # ' + order)
        current = customer_inquiry.ensure(self.store, self.view, self.buyer)
        summary, _, sources = self.summary()
        self.assertEqual(summary['channel'], 'Amazon')
        self.assertEqual(sources['channel']['purchase_order'], order)

        saved = customer_profiles.manual_save(self.store, self.buyer, {'order_number':'IKA22222'},
            [], 0, 'Staff', 'current', inquiry_revision=current['revision'])
        summary, _, sources = self.summary()
        self.assertEqual(summary['order_number'], 'IKA22222')
        self.assertNotIn('channel', summary)
        self.assertNotIn('channel', sources)

        customer_profiles.manual_save(self.store, self.buyer, {'channel':'Walmart'},
            [], saved['revision'], 'Staff', 'current', inquiry_revision=current['revision'])
        summary, _, sources = self.summary()
        self.assertEqual(summary['channel'], 'Walmart')
        self.assertEqual(sources['channel']['method'], 'manual')

    def test_manual_order_correction_excludes_mismatched_ocr_channel_candidates(self):
        self.add('My Break X1 is defective.')
        self.view['attachment_readings'] = [image_evidence.local(dict(
            kind='image', status='read', engine='tesseract', confidence=.96,
            message_id='0', index=0, filename='receipt.jpg',
            text='Order number: ABC12345\nPurchase Platform: Amazon'))]
        current = customer_inquiry.ensure(self.store, self.view, self.buyer)
        summary, _, sources = self.summary()
        self.assertEqual(summary['channel'], 'Amazon')
        self.assertEqual(summary['order_number'], 'ABC12345')
        self.assertIn(0, [c.get('attachment_index') for c in sources['channel']['channel_evidence']])

        customer_profiles.manual_save(self.store, self.buyer, {'order_number':'IKA22222'},
            [], 0, 'Staff', 'current', inquiry_revision=current['revision'])
        summary, _, sources = self.summary()
        self.assertEqual(summary['order_number'], 'IKA22222')
        self.assertNotIn('channel', summary)
        self.assertNotIn('channel', sources)

    def test_manual_order_correction_excludes_persisted_and_legacy_receipt_channels(self):
        self.add('My Break X1 is defective.')
        self.view['attachment_readings'] = [image_evidence.local(dict(
            kind='image', status='read', engine='tesseract', confidence=.96,
            message_id='0', index=0, filename='receipt.jpg',
            text='Order number: ABC12345\nPurchase Platform: Amazon'))]
        customer_profiles.ingest_enriched(self.view, self.store)
        profile = self.store.customer(self.buyer)
        records = profile['purchases'] + profile['product_clues']
        channel = next(row['sources']['channel'] for row in records if row.get('channel') == 'Amazon')
        self.assertEqual(channel['method'], 'attachment_ocr')
        self.assertEqual(channel.get('attachment_index'), 0)
        self.assertEqual(self.summary()[0]['order_number'], 'ABC12345')

        legacy = dict(channel)
        legacy.pop('attachment_index')
        customer_profiles.merge_customer(self.store, self.buyer, [legacy], 'current')
        profile = self.store.customer(self.buyer)
        self.assertIn(legacy, [c for row in profile['purchases'] + profile['product_clues']
                               for c in row['evidence']])
        current = customer_inquiry.ensure(self.store, self.view, self.buyer)
        customer_profiles.manual_save(self.store, self.buyer, {'order_number':'IKA22222'},
            profile['purchases'], profile['revision'], 'Staff', 'current', inquiry_revision=current['revision'])
        summary, _, sources = self.summary()
        self.assertEqual(summary['order_number'], 'IKA22222')
        self.assertNotIn('channel', summary)
        self.assertNotIn('channel', sources)

    def test_receipt_channel_survives_order_case_difference(self):
        self.add('My Break X1 is defective.')
        self.view['attachment_readings'] = [image_evidence.local(dict(
            kind='image', status='read', engine='tesseract', confidence=.96,
            message_id='0', index=0, filename='receipt.jpg',
            text='Order number: ika11111\nPurchase Platform: Amazon'))]
        current = customer_inquiry.ensure(self.store, self.view, self.buyer)
        customer_profiles.manual_save(self.store, self.buyer, {'order_number':'IKA11111'},
            [], 0, 'Staff', 'current', inquiry_revision=current['revision'])
        summary, _, sources = self.summary()
        self.assertEqual(summary['order_number'], 'IKA11111')
        self.assertEqual(summary.get('channel'), 'Amazon')
        self.assertEqual(sources['channel']['method'], 'attachment_ocr')

    def test_ocr_channel_checks_order_on_same_attachment_only(self):
        receipt = image_evidence.local(dict(kind='image', status='read', confidence=.96,
            message_id='m', index=0, text='Order number: IKA11111\nPurchase Platform: Amazon'))
        self.view['attachment_readings'] = [receipt]
        inquiry = {'latest_message_id':'m'}
        for mid, index, order, keep in [('m', 0, 'IKA22222', False), ('m', 0, 'IKA11111', True),
                                        ('m', 1, 'IKA22222', True), ('other', 0, 'IKA22222', True)]:
            with self.subTest(mid=mid, index=index, order=order):
                summary = dict(channel='Amazon', order_number=order)
                sources = {'channel':dict(method='attachment_ocr', message_id=mid, index=index)}
                purchase_channels.project(summary, sources, [], [], inquiry, self.view)
                if keep:
                    self.assertEqual(summary['channel'], 'Amazon')
                    self.assertEqual(sources['channel']['method'], 'attachment_ocr')
                else:
                    self.assertNotIn('channel', summary)
                    self.assertNotIn('channel', sources)

    def test_amazon_existing_order_reopen_and_manual_override(self):
        order='123-1234567-7654321'
        self.add('My Break X2 is defective. Amazon Order # '+order)
        old=[c for c in extract_candidates(self.view) if c['field']!='channel']
        customer_profiles.merge_customer(self.store,self.buyer,old,'current')
        self.assertFalse(self.store.customer(self.buyer)['purchases'][0].get('channel'))
        self.assertEqual(customer_profiles.ingest(self.view,s=self.store),1)
        self.assertEqual(customer_profiles.ingest(self.view,s=self.store),0)
        self.assertEqual(self.summary(['Break X2'])[0],dict(product='Break X2',channel='Amazon',order_number=order))
        self.assertEqual([(r['order_number'],r.get('channel')) for r in self.store.customer(self.buyer)['purchases']],[(order,'Amazon')])
        self.add('The problem is still there.')
        cached={'models':['Break X2'],'relevant_facts':[['0','order_number',order]],'latest_message_id':'1'}
        summary=customer_inquiry.product_summary(self.view,self.buyer,cached,self.store.customer(self.buyer),self.store.mailbox)[0]
        self.assertEqual(summary['channel'],'Amazon')
        self.assertNotIn('channel',customer_inquiry.product_summary(self.view,self.buyer,
            {**cached,'models':['Shell S2']},self.store.customer(self.buyer),self.store.mailbox)[0])
        current=customer_inquiry.ensure(self.store,self.view,self.buyer)
        for value in ('Walmart',''):
            profile=self.store.customer(self.buyer)
            customer_profiles.manual_save(self.store,self.buyer,{'channel':value},profile['purchases'],
                profile['revision'],'test','current',inquiry_revision=current['revision'])
            customer_profiles.ingest(self.view,s=self.store)
            summary=customer_inquiry.product_summary(self.view,self.buyer,cached,self.store.customer(self.buyer),self.store.mailbox)[0]
            self.assertEqual(summary.get('channel',''),'Walmart、Amazon' if value else '')
