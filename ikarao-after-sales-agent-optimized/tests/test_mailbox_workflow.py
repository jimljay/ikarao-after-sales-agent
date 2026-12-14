"""Pending/replied metadata and selected-thread preparation; synthetic mail only."""
import asyncio
import unittest
from unittest.mock import MagicMock,patch
import test_api
import test_workbench
from app import main
from app.mailbox_workflow import classify_thread, list_threads

BOX='support@ikarao.com'

def message(mid, sender='customer@example.com', labels=(), **headers):
    values={'From':sender,'Subject':'Question','Message-ID':'<'+mid+'@example.com>',**headers}
    return {'id':mid,'labelIds':list(labels),'payload':{'headers':[{'name':k,'value':v} for k,v in values.items()]}}

def thread(*messages):return {'id':'t1','messages':list(messages)}

class TestMailboxClassification(unittest.TestCase):
    def test_read_unread_and_drafts_do_not_establish_a_reply(self):
        for labels in ([],['UNREAD']):
            row=classify_thread(thread(message('m1',labels=labels),message('d1',BOX,['DRAFT'])),BOX)
            self.assertEqual(row['reply_state'],'pending')
        row=classify_thread(thread(message('m1',labels=['UNREAD']),message('m2',BOX,['SENT'])),BOX)
        self.assertEqual(row['reply_state'],'replied')
        self.assertEqual(row['last_reply_message_id'],'m2')
    def test_customer_reply_reopens_and_agent_draft_must_reference_latest_customer(self):
        old=message('d1',BOX,['DRAFT'],**{'X-Ikarao-Draft-Source':'agent-v1','In-Reply-To':'<m1@example.com>'})
        messages=[message('m1'),message('m2',BOX,['SENT']),message('m3'),old]
        row=classify_thread(thread(*messages),BOX)
        self.assertEqual(row['reply_state'],'pending');self.assertFalse(row['has_agent_draft'])
        current=message('d2',BOX,['DRAFT'],**{'X-Ikarao-Draft-Source':'agent-v1','In-Reply-To':'<m3@example.com>'})
        self.assertTrue(classify_thread(thread(*messages,current),BOX)['has_agent_draft'])
    def test_bounces_marketing_and_autoresponses_are_not_customer_tasks(self):
        for msg in [message('m','mailer-daemon@example.com'),message('m',Subject='Delivery Status Notification (Failure)'),
                    message('m',**{'Auto-Submitted':'auto-replied'}),message('m',Precedence='bulk'),message('receipt','invoice+test@stripe.com',Subject='Your receipt from Seel Inc.')]:
            self.assertIsNone(classify_thread(thread(msg),BOX))
        row=classify_thread(thread(message('m1'),message('m2',BOX,['SENT'],**{'Auto-Submitted':'auto-replied'})),BOX)
        self.assertEqual(row['reply_state'],'pending')
    def test_known_website_form_is_not_filtered_as_marketing(self):
        form=message('m','no-reply@powerfulform.com',Subject='Amazon Product Support!',
                     **{'Auto-Submitted':'auto-generated','Precedence':'bulk'})
        self.assertEqual(classify_thread(thread(form),BOX)['reply_state'],'pending')
    def test_listing_batches_metadata_and_never_downloads_mail_bodies(self):
        client=MagicMock();client.support_email=BOX
        api=client.service.users.return_value.threads.return_value
        api.list.return_value.execute.return_value={'threads':[{'id':'t1'},{'id':'t2'}],'nextPageToken':'next'}
        data={'t1':thread(message('m1')),'t2':{'id':'t2','messages':[message('m2'),message('m3',BOX,['SENT'])]}}
        def batch(callback):
            value=MagicMock();calls=[]
            value.add.side_effect=lambda req,request_id:calls.append(request_id)
            value.execute.side_effect=lambda:[callback(tid,data[tid],None) for tid in calls]
            return value
        client.service.new_batch_http_request.side_effect=batch
        result=list_threads(client,'pending')
        self.assertEqual([r['id'] for r in result['threads']],['t1'])
        self.assertEqual(result['next_page_token'],'next')
        for call in api.get.call_args_list:
            self.assertEqual(call.kwargs['format'],'metadata')
        self.assertNotIn('is:unread',api.list.call_args.kwargs['q'])

class TestSelectedPreparation(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def setup_thread(self):
        # These tests manually step the durable worker. The on-demand integration
        # suite exercises immediate by-ID execution on a persistent event loop.
        launcher=patch('app.review_routes.start_selected_job')
        launcher.start();self.addCleanup(launcher.stop)
        self.ops.configure_auto_scan(main.get_settings().support_email,True,60,3,True)
        self.gmail.read_review_thread.return_value={**self.data,'latest_rfc_id':'<t1@example.com>',
            'turns':[{'id':'m-t1','sender':'customer@example.com','body':'Please help','is_support':False}]}
        self.gmail.read_archived_thread.return_value=self.gmail.read_review_thread.return_value
        self.gmail.find_workbench_draft=MagicMock(return_value=None)
        self.gmail.list_workbench_threads=MagicMock(return_value={'threads':[{'id':'t1','reply_state':'pending'}],'next_page_token':''})
    def test_paused_scan_starts_selected_thread_without_filling_a_generic_reply(self):
        self.setup_thread()
        self.ops.configure_auto_scan(main.get_settings().support_email,False,60,3,True)
        result=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(result.json()['status'],'preparing')
        self.assertEqual(result.json()['provisional']['body'],'')
        self.assertTrue(result.json()['job_id'])
        self.assertFalse(self.ops.auto_scan(main.get_settings().support_email)['enabled'])
    def test_list_is_authenticated_read_only_and_does_not_archive(self):
        self.setup_thread()
        self.assertEqual(self.client.get('/review/mailbox').status_code,401)
        self.assertEqual(self.client.get('/review/mailbox',headers=test_api.HEADERS).status_code,200)
        self.assertEqual(self.client.get('/review/history',headers=test_api.HEADERS).json()['total'],0)
        self.runner.process_ticket.assert_not_called();self.assertEqual(self.ops.jobs(),[])
    def test_existing_agent_draft_is_ready_without_model_or_queue(self):
        self.setup_thread();self.gmail.find_workbench_draft.return_value=self.data
        response=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(response.status_code,200);self.assertEqual(response.json()['status'],'ready')
        self.runner.process_ticket.assert_not_called();self.assertEqual(self.ops.jobs(),[])
    def test_selection_queues_one_task_then_reuses_even_if_already_processed(self):
        self.setup_thread()
        response=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(response.status_code,200)
        again=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(response.json()['job_id'],again.json()['job_id']);self.assertEqual(len(self.ops.jobs()),1)
        # Prior processing and unrelated manual draft do not suppress an explicitly selected reply.
        main.get_state_store().mark_processed('m-t1','t1','old')
        self.gmail.thread_has_draft_for_rfc_id=MagicMock(return_value=True)
        asyncio.run(main.run_one_job())
        self.assertEqual(len(self.gmail.created),1);self.assertEqual(self.runner.process_ticket.call_count,1)
        self.assertEqual(self.runner.process_ticket.call_args.args[0]['reply_language'],'en')
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()
        self.gmail.find_workbench_draft.return_value=self.data
        result=asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1'))
        self.assertEqual(result['action'],'draft_available');self.assertEqual(len(self.gmail.created),1)
    def test_deleted_draft_can_be_prepared_again_after_completed_job(self):
        self.setup_thread()
        first=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True}).json()
        asyncio.run(main.run_one_job())
        # Simulate deletion of the generated draft before another explicit selection.
        second=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True}).json()
        self.assertNotEqual(first['job_id'],second['job_id'])
        again=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True}).json()
        self.assertEqual(second['job_id'],again['job_id'])

    def test_changed_or_answered_conversation_does_not_generate(self):
        self.setup_thread()
        with self.assertRaisesRegex(RuntimeError,'conversation_changed'):
            asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='old'))
        self.gmail.read_review_thread.return_value['turns'].append({'id':'reply','is_support':True})
        response=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(response.status_code,409);self.runner.process_ticket.assert_not_called()
