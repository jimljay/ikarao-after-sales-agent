"""Independent selection latency and isolation; all mail I/O is synthetic."""
import asyncio,time,unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import test_api,test_workbench
from app import main,review_routes

class IndependentFastPrepare(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown

    def thread(self,tid):
        return {'thread_id':tid,'latest_rfc_id':'<'+tid+'@example.test>','thread_revision':'revision-'+tid,
                'turns':[{'id':'message-'+tid,'sender':tid+'@example.test','body':'The microphone buzzes. See attached video.',
                          'attachments':[{'filename':tid+'.mov','mime_type':'video/quicktime'}]}]}

    def test_slow_lookup_returns_blank_composer_while_batch_paused_and_busy(self):
        self.ops.acquire('mailbox-work','synthetic-batch',120)
        old=self.ops.enqueue('scan',{},'old-scan')[0]
        async def slow(*args):
            await asyncio.sleep(5)
            return None
        async def check():
            with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda tid:self.thread(tid))), \
                 patch.object(review_routes,'gmail',side_effect=slow),patch.object(review_routes,'start_selected_job') as start:
                began=time.monotonic();response=await review_routes.prepare_reply('alpha',review_routes.AutoDraftConsent(confirmed=True))
                self.assertLess(time.monotonic()-began,1.5)
                self.assertEqual(response['provisional']['body'], '')
                self.assertEqual(response['provisional']['message_id'],'message-alpha')
                self.assertEqual(response['thread']['thread_id'],'alpha')
                start.assert_called_once_with(response['job_id'])
                self.assertFalse(self.ops.auto_scan(main.get_settings().support_email)['enabled'])
                self.assertEqual(self.ops.get('job:'+old['id'])['status'],'queued')
        asyncio.run(check())

    def test_random_selected_messages_and_reopen_share_their_own_job(self):
        async def check():
            with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda tid:self.thread(tid))), \
                 patch.object(review_routes,'gmail',AsyncMock(return_value=None)),patch.object(review_routes,'start_selected_job'):
                rows=[await review_routes.prepare_reply(t,review_routes.AutoDraftConsent(confirmed=True)) for t in ['alpha','beta','gamma','alpha']]
            self.assertEqual(rows[0]['job_id'],rows[3]['job_id'])
            self.assertEqual(len({r['job_id'] for r in rows}),3)
            self.assertEqual([r['provisional']['message_id'] for r in rows],['message-alpha','message-beta','message-gamma','message-alpha'])
        asyncio.run(check())

    def test_existing_saved_draft_skips_job_and_provisional(self):
        async def check():
            with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda tid:self.thread(tid))), \
                 patch.object(review_routes,'gmail',AsyncMock(return_value=self.data)), \
                 patch.object(review_routes,'draft_details',AsyncMock(return_value=self.data)), \
                 patch.object(review_routes,'start_selected_job') as start:
                response=await review_routes.prepare_reply('t1',review_routes.AutoDraftConsent(confirmed=True))
            self.assertEqual(response,{'status':'ready','draft':self.data});start.assert_not_called()
        asyncio.run(check())

    def test_no_model_leaves_blank_manual_composer_without_a_job(self):
        main._settings=replace(main.get_settings(),llm_api_key='')
        async def check():
            with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda tid:self.thread(tid))), \
                 patch.object(review_routes,'gmail',AsyncMock(return_value=None)),patch.object(review_routes,'start_selected_job') as start:
                response=await review_routes.prepare_reply('alpha',review_routes.AutoDraftConsent(confirmed=True))
            self.assertEqual(response['provisional']['body'], '')
            self.assertIsNone(response['job_id'])
            start.assert_not_called()
        asyncio.run(check())
