"""Synthetic Gmail history through the mirror, queue, worker, save and reopen."""
import asyncio
import os
import time
import unittest
from unittest.mock import MagicMock, patch

import test_api
import test_workbench
from test_stability_backend import raw
from app import main, mail_sync, inbound_drafts, review_routes
from app.gmail_client import GmailServiceClient


class InboundDrafts(unittest.TestCase):
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown

    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        self.addCleanup(patch.stopall)
        self.state=self.ops.configure_auto_scan(self.settings.support_email,True,300,5)
        self.remote=object.__new__(GmailServiceClient)
        self.remote.support_email=self.settings.support_email
        self.remote.service=MagicMock()
        self.thread=raw('t1','Can you help with my microphone?')
        self.thread['messages'][0]['internalDate']=str(int(time.time()*1000)+5000)
        self.remote.service.users().history().list().execute.return_value={
            'historyId':'111','history':[{'id':'111','messagesAdded':[{'message':{'id':'mt1','threadId':'t1','labelIds':['INBOX']}}]}]}
        self.remote.service.users().threads().get().execute.return_value=self.thread
        def read_many(client,items,make,receive):
            for item in items:receive(item['id'],make(item).execute(),None)
        patch('app.gmail_batch.read_many',side_effect=read_many).start()
        self.gmail.get_profile=lambda:{'emailAddress':self.remote.support_email,'historyId':'111'}
        self.gmail.archive_history_changes=lambda history,token:mail_sync.changes(self.remote,history,token)
        self.gmail.fetch_thread_context=self.remote.fetch_thread_context
        self.gmail.get_latest_message_id=lambda tid:'mt1'
        self.gmail.find_workbench_draft=MagicMock(return_value=None)
        self.archive=mail_sync.store()
        self.archive.update_state(phase='incremental',history_id='110',older_complete=True)
        patch.dict(os.environ,MAIL_SYNC_ENABLED='true',MAIL_ARCHIVE_MIN_FREE_BYTES='0').start()

    def ingest(self):
        asyncio.run(mail_sync.tick(force=True))
        self.assertEqual(self.archive.state()['history_id'],'111')
        self.assertEqual(self.archive.get('t1',include_state=True)['reply_state'],'pending')
        self.runner.process_ticket.assert_not_called()
        self.assertFalse(self.gmail.created)

    def prepare(self):
        return asyncio.run(review_routes.prepare_reply('t1',review_routes.PrepareSelected(confirmed=True,message_id='mt1')))

    def test_ingest_restart_then_open_repeatedly(self):
        self.ingest()
        # New store object, same persisted cursor and pending handoff; re-delivery is idempotent.
        self.archive.update_state(inbound_arrivals=[('t1','mt1')])
        asyncio.run(main.automatic_scan_tick())
        job=self.ops.jobs()[0]
        self.assertEqual(job['type'],'inbound_draft')
        self.assertEqual(self.prepare()['job_id'],job['id'])
        self.gmail.find_workbench_draft.assert_not_called()
        self.assertTrue(asyncio.run(main.run_one_job()))
        self.assertEqual(len(self.gmail.created),1)
        self.runner.process_ticket.assert_awaited_once()
        view=self.archive.get('t1')
        self.gmail.read_review_draft=MagicMock(return_value={**view,'thread_id':'t1','id':'draft-1',
            'parent_rfc_id':view['latest_rfc_id'],'latest_message_id':'mt1','body':self.gmail.created[0]['reply_body']})
        for _ in range(3):
            preview=self.prepare()
            self.assertEqual(preview['provisional']['body'],self.gmail.created[0]['reply_body'])
            result=asyncio.run(review_routes.verify_current_snapshot('t1','mt1',True))
            self.assertEqual(result['raw']['id'],'draft-1')
        self.gmail.read_review_draft.assert_called_once()
        self.archive.update_state(inbound_arrivals=[('t1','mt1')])
        asyncio.run(main.automatic_scan_tick())
        self.assertEqual(len(self.ops.jobs()),1)
        self.assertFalse(asyncio.run(main.run_one_job()))
        self.assertEqual(len(self.gmail.created),1)
        self.runner.process_ticket.assert_awaited_once()

    def test_external_draft_wins(self):
        self.ingest()
        self.gmail.find_workbench_draft.return_value={'id':'external','thread_id':'t1','parent_rfc_id':'<t1@example.test>'}
        asyncio.run(main.automatic_scan_tick())
        self.assertTrue(asyncio.run(main.run_one_job()))
        self.assertFalse(self.gmail.created)
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.ops.jobs()[0]['result']['results'][0]['draft_id'],'external')

    def test_enqueue_failure_retries_and_closed_work_is_skipped(self):
        self.ingest()
        with patch.object(self.ops,'enqueue',side_effect=OSError('synthetic queue failure')):
            with self.assertRaises(OSError):inbound_drafts.dispatch(self.ops,self.state)
        self.assertEqual(self.archive.state()['history_id'],'111')
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),1)
        with patch('app.mail_ad_gate.already_confirmed',return_value=True):
            self.assertTrue(asyncio.run(main.run_one_job()))
        self.runner.process_ticket.assert_not_called()
        self.assertFalse(self.gmail.created)

    def test_pause_and_old_snapshot_do_not_generate(self):
        self.ingest()
        self.ops.configure_auto_scan(self.settings.support_email,False,300,5)
        asyncio.run(main.automatic_scan_tick())
        self.assertFalse(self.ops.jobs())
        self.assertFalse(self.gmail.created)
        # No event is produced by reading the old snapshot on selection or recovery sweeps.
        mail_sync.save_raw(self.remote,self.thread)
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)

    def test_late_support_reply_and_new_customer_message_fence_old_job(self):
        self.ingest()
        inbound_drafts.dispatch(self.ops,self.state)
        job=self.ops.jobs()[0]
        for sender in ('support@ikarao.com','another@example.test'):
            with self.subTest(sender=sender):
                later=raw('t1','Synthetic next message',sender)
                later['historyId']='222'
                later['messages'][0]['id']='next'
                later['messages'][0]['internalDate']=str(int(self.thread['messages'][0]['internalDate'])+1)
                if sender==self.settings.support_email:
                    later['messages'][0]['labelIds']=['SENT']
                later['messages'].insert(0,self.thread['messages'][0])
                mail_sync.save_raw(self.remote,later)
                self.assertEqual(asyncio.run(main.execute_job(job))['skipped'],1)
        self.gmail.find_workbench_draft.assert_not_called()
        self.runner.process_ticket.assert_not_called()

    def test_failure_after_model_leaves_original_and_allows_retry(self):
        self.ingest()
        inbound_drafts.dispatch(self.ops,self.state)
        async def customer_replied(context):
            self.gmail.get_latest_message_id=lambda tid:'next'
            return test_api.good_result()
        self.runner.process_ticket.side_effect=customer_replied
        self.assertTrue(asyncio.run(main.run_one_job()))
        self.assertEqual(self.ops.jobs()[0]['status'],'queued')
        self.assertFalse(self.gmail.created)
        self.assertIsNone(review_routes.archive().draft_hint('t1','mt1'))

    def test_repair_and_two_mailboxes(self):
        self.ingest()
        self.archive.repair('t1','delta','synthetic')
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)
        other=mail_sync.MailArchive(self.archive.path,'second@example.test')
        with patch('app.inbound_drafts.store',return_value=other):
            self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)
        self.archive.repair('t1')
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),1)

    def test_label_only_or_outgoing_history_does_not_publish_arrival(self):
        record={'id':'mt1','threadId':'t1'}
        self.remote.service.users().history().list().execute.return_value={'historyId':'111','history':[
            {'id':'111','labelsAdded':[{'message':record}],'messagesAdded':[{'message':{**record,'labelIds':['SENT']}}]}]}
        asyncio.run(mail_sync.tick(force=True))
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)
        self.assertEqual(self.archive.state()['history_id'],'111')

    def test_ingestion_of_predeployment_backlog_does_not_start_generation(self):
        self.thread['messages'][0]['internalDate']=str(self.state['received_after_ms']+1)
        self.archive.update_state(inbound_draft_since_ms=self.state['received_after_ms']+100)
        self.ingest()
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)
        self.assertFalse(self.ops.jobs())
