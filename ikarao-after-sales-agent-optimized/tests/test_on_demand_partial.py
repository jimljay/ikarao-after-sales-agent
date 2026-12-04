import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch

import test_api
import test_workbench
from app import main,review_routes
from app.attachment_reply import check
from app.document_reading import inspect_files,prepare_context
from app.quick_reply import first_reply
from app.review_attachments import AttachmentError


class PartialReading(unittest.TestCase):
    def test_mixed_files_keep_text_and_distinguish_retryable_denied_unsupported(self):
        items=[{'index':i,'message_id':'m','filename':name,'mime_type':mime}
               for i,(name,mime) in enumerate([('a.txt','text/plain'),('a.mov','video/quicktime'),
                   ('a.pdf','application/pdf'),('b.pdf','application/pdf')])]
        ctx={'thread_id':'t','attachments':items,'turns':[]}
        archive=Mock();archive.reading.return_value=None
        with patch('app.review_attachments.read_attachment',side_effect=[{'data':b'Order IKA1234'},TimeoutError(),AttachmentError('no',403)]) as read,patch('app.mail_sync.store',return_value=archive):
            result=inspect_files(ctx,prepare_context(None,ctx))
        self.assertEqual(read.call_count,3)
        self.assertIn('IKA1234',result['attachment_text'])
        self.assertEqual([r['status'] for r in result['attachment_readings']],['read','unsupported','retryable_error','failed'])
        self.assertEqual([r['retryable'] for r in result['attachment_readings']],[False,False,True,False])
        self.assertFalse(result['attachments'])

    def test_attachment_review_rejects_invented_video_observation_and_handles_timeout(self):
        bad='I watched your video and the amplifier is broken.'
        safe='Thanks for sending the clip. Can you describe the sound you hear?'
        p=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text='{"accepted":false,"revised_reply":"'+safe+'"}')))
        ctx={'attachment_readings':[{'status':'unsupported','filename':'test.mp4'}]}
        self.assertEqual(asyncio.run(check(p,bad,ctx,'See the clip.',{},'en')),(safe,'revised'))
        p.generate_with_tools.side_effect=TimeoutError()
        text,status=asyncio.run(check(p,bad,ctx,'Siehe Anhang.',{},'de'))
        self.assertEqual(status,'acknowledgement');self.assertIn('Anhang',text);self.assertNotIn('broken',text)


class Selected(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown

    def test_explicit_thread_bypasses_earlier_fifo_and_busy_bulk_mailbox(self):
        old=self.ops.enqueue('scan',{},'older')[0]
        chosen=self.ops.enqueue('workbench_prepare',{'thread_id':'search-old','message_id':'selected'},'selected')[0]
        self.ops.acquire('mailbox-work','slow-auto',900)
        execute=AsyncMock(return_value={'processed':1,'results':[]})
        with patch.object(main,'execute_job',execute):
            async def select_now():
                review_routes.start_selected_job(chosen['id'])
                await asyncio.gather(*review_routes._selected_jobs)
            asyncio.run(select_now())
        self.assertEqual(execute.await_args.args[0]['payload']['thread_id'],'search-old')
        self.assertEqual(self.ops.get('job:'+old['id'])['status'],'queued')
        self.assertEqual(self.ops.get('job:'+chosen['id'])['status'],'completed')

    def test_manual_editor_is_bound_to_the_original_message_and_reuses_saved_text(self):
        view={'thread_id':'t1','latest_rfc_id':'<m@test>','thread_revision':'a'*64,
              'turns':[{'id':'m','sender':'buyer@example.com','body':'Bonjour, merci.'}]}
        self.gmail.read_review_thread.return_value=view
        self.gmail.find_workbench_draft=Mock(return_value={**self.data,'body':'Existing staff draft'})
        self.gmail.prepare_manual_reply=Mock(side_effect=AssertionError('existing reply must survive'))
        url='/review/threads/t1/manual-draft'
        stale=self.client.post(url,headers=test_api.HEADERS,json={'confirmed':True,'message_id':'old'})
        self.assertEqual(stale.status_code,409)
        ready=self.client.post(url,headers=test_api.HEADERS,json={'confirmed':True,'message_id':'m'})
        self.assertEqual(ready.status_code,200)
        self.assertTrue(ready.json()['existing'])
        self.assertEqual(ready.json()['draft']['body'],'Existing staff draft')
        self.gmail.prepare_manual_reply.assert_not_called()

    def test_short_chinese_thanks_is_not_an_english_request_for_more_information(self):
        reply=first_reply({'turns':[{'id':'m','body':'谢谢！'}]})
        self.assertEqual(reply['language'],'zh')
        self.assertIn('不客气',reply['body'])

    def test_deadline_with_slow_draft_lookup_no_model_wait(self):
        view={'thread_id':'t','latest_rfc_id':'<m@test>','thread_revision':'a'*64,
              'turns':[{'id':'m','sender':'buyer@example.com','body':'Danke','role':'customer'}]}
        async def slow(*args):
            await asyncio.sleep(3)
            return None
        async def run():
            with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda _:view)),patch.object(review_routes,'gmail',side_effect=slow),patch.object(main,'run_one_job',AsyncMock()):
                start=time.perf_counter()
                r=await review_routes.prepare_reply('t',review_routes.AutoDraftConsent(confirmed=True))
                elapsed=time.perf_counter()-start
                self.assertLess(elapsed,2.0)
                self.assertEqual(r['provisional']['message_id'],'m')
                self.assertIn('gerne',r['provisional']['body'].lower())
                self.assertTrue(r['job_id'])
        asyncio.run(run())
