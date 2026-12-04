import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_workbench
from app import main, review_routes
from app.document_reading import enrich_for_draft
from app.email_parser import should_skip_message, shopify_notice
from app.customer_history import identity
from app.mail_archive import MailArchive
from app.quick_reply import RECEIVED,first_reply


class NoticeClassification(unittest.TestCase):
    def test_trusted_payout_and_forwarded_customer_contact_are_distinct(self):
        headers={'from':'Shopify <mailer@shopify.com>'}
        for subject in ['2026年12月1日 的交易款项（HK$100.00 HKD）','Payout for Jul 12','Your $12.34 payout is on its way']:
            self.assertEqual(shopify_notice({**headers,'subject':subject}),'shopify_payout')
            self.assertFalse(shopify_notice({'from':'buyer@example.test','subject':'Fwd: '+subject}))
        subject='New customer message on December 3'
        self.assertFalse(should_skip_message({**headers,'auto-submitted':'auto-generated','subject':subject},'support@example.test')[0])
        view={'turns':[{'sender':headers['from'],'subject':subject,'body':'Email: buyer@example.test\nMessage: My speaker cannot charge.'}]}
        self.assertEqual(identity(view,'support@example.test'),'buyer@example.test')
        view['turns'][0]['reply_to']='other@example.test'
        self.assertFalse(identity(view,'support@example.test'))
        view['turns'][0]['body']='Message: Please help with the microphone.'
        self.assertEqual(identity(view,'support@example.test'),'other@example.test')

    def test_one_time_local_reclassification_includes_archived_mail_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'mail.db';box='support@example.test';s=MailArchive(path,box)
            for i,state in enumerate(['pending','replied']):
                view={'thread_id':str(i),'subject':'Payout for Nov 1','turns':[{'id':str(i),'received_ms':1}]}
                s.save(view,{'subject':view['subject'],'sender':'Shopify <mailer@shopify.com>',
                       'customer':'Shopify <mailer@shopify.com>','reply_state':state},['mailer@shopify.com'])
            with s.connection() as db:db.execute('DELETE FROM mail_migrations')
            for _ in range(2):
                archive=MailArchive(path,box)
                rows=archive.customer('mailer@shopify.com')
                self.assertEqual({row['id']:row['reply_state'] for row in rows},{'0':'notice','1':'replied'})
                self.assertTrue(archive.get('0')['turns'])


class SelectedReply(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def test_legacy_machine_draft_is_replaced_only_by_a_revision_bound_preview(self):
        existing={**self.data,'created_by_agent':True,'body':RECEIVED['en']}
        self.gmail.find_workbench_draft=MagicMock(return_value=existing)
        async def check():
            first=await review_routes.draft_details(existing)
            self.assertEqual(first['reply_body'],'')
            for _ in range(2):
                result=await main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1')
                self.assertEqual(result['action'],'draft_available')
            details=await review_routes.draft_details(existing)
            self.assertFalse(details['saved'])
            self.assertEqual(details['body'],self.runner.process_ticket.return_value['draft_reply'])
            self.assertEqual(self.runner.process_ticket.await_count,1)
            self.assertEqual(existing['body'],RECEIVED['en'])
            review_routes.archive().event('t1',existing['id'],'edited',{'reply_body':RECEIVED['en']})
            self.assertEqual((await review_routes.draft_details(existing))['reply_body'],RECEIVED['en']+'\n\nBest regards,\nIkarao Team')
        asyncio.run(check())
        self.gmail.update_review_draft.assert_not_called()
        self.assertEqual(self.gmail.created,[])

    def test_human_source_and_composer_save_protect_exact_template_text(self):
        for row in [{'created_by_agent':False},{'created_by_agent':True,'composer_saved':True}]:
            view={**self.data,**row,'body':RECEIVED['en']}
            self.assertIsNone(review_routes.archive().legacy_preview(view))
        review_routes.archive().event('t1',self.data['id'],'generated',{'draft_reply':'Previously generated different text.'})
        externally_changed={**self.data,'created_by_agent':True,'body':RECEIVED['en']}
        self.assertIsNone(review_routes.archive().legacy_preview(externally_changed))
        self.assertEqual(first_reply({'turns':[{'body':'The speaker is not working.'}]})['body'],'')
        self.assertIn('welcome',first_reply({'turns':[{'body':'Thanks!'}]})['body'])

    def test_selected_notice_starts_no_model_or_gmail_draft_lookup(self):
        view={'thread_id':'t1','subject':'Payout for Nov 1','turns':[{'id':'m','sender':'mailer@shopify.com'}]}
        with patch('app.mail_sync.store') as store,patch.object(review_routes,'start_selected_job') as start,patch.object(review_routes,'gmail') as gmail:
            store.return_value.get.return_value=view
            result=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
            self.assertEqual(result.json()['status'],'notice')
            with patch('app.customer_erp.current') as erp,patch('app.inquiry_resolution.resolve') as resolve:
                profile=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
                self.assertEqual(profile.status_code,409)
                erp.assert_not_called();resolve.assert_not_called()
            start.assert_not_called();gmail.assert_not_called()

    def test_generation_failure_is_not_persisted_as_a_generic_greeting(self):
        self.runner.process_ticket.return_value={'draft_reply':RECEIVED['en'],'status_label':'AI-Draft-Ready','processing_error':False}
        with self.assertRaisesRegex(RuntimeError,'generic_machine_placeholder'):
            asyncio.run(main.handle_thread('t1'))
        self.assertEqual(self.gmail.created,[])

    def test_pending_attachment_does_not_gate_generation_and_reads_are_shared(self):
        async def check():
            release=asyncio.Event()
            view={'thread_id':'file','turns':[{'id':'m','body':'The LED is red.'}],
                  'attachments':[{'message_id':'m','index':0,'filename':'photo.png'}]}
            async def slow(ctx):
                await release.wait()
                return {**ctx,'attachments':[],'attachment_readings':[],'attachment_text':'complete'}
            with patch('app.document_reading.enrich',AsyncMock(side_effect=slow)) as enrich,patch('app.document_reading.DRAFT_READING_BUDGET',.01):
                try:
                    a,b=await asyncio.gather(enrich_for_draft(view),enrich_for_draft(view))
                    self.assertEqual(a,b)
                    self.assertEqual(a['attachment_readings'][0]['status'],'pending')
                    self.assertEqual(a['turns'],view['turns'])
                    self.assertFalse(a['attachment_text'])
                    enrich.assert_awaited_once()
                finally:
                    release.set();await asyncio.sleep(0)
        asyncio.run(check())
