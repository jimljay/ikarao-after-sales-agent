"""Interrupted threads.list pages, using only generated revisions and fake Gmail."""
import asyncio
import unittest
from unittest.mock import MagicMock, patch

import test_api
import test_workbench
from app import mail_sync, main
from app.gmail_client import GmailServiceClient
from test_gmail_quota import refusal
from test_stability_backend import raw


class PageResume(unittest.TestCase):
    ready = test_api.TestAPI.ready
    tearDown = test_workbench.TestWorkbench.tearDown

    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        self.remote = object.__new__(GmailServiceClient)
        self.remote.support_email = main.get_settings().support_email
        self.remote.service = MagicMock()
        self.api = self.remote.service.users.return_value
        self.listing = {'threads':[{'id':'a'},{'id':'b'}]}
        self.api.threads.return_value.list.return_value.execute.return_value = self.listing
        self.versions = {'a':'111','b':'112'}
        self.calls = []
        self.fail = True
        def batch(client,items,make,receive):
            self.calls.append([i['id'] for i in items])
            for item in items:
                tid = item['id']
                if self.fail and tid=='b':
                    self.fail = False
                    raise refusal('userRateLimitExceeded',125)
                version=self.versions[tid]
                message=raw(tid,'Synthetic revision '+version)
                message['historyId']=version
                message['messages'][0]['id']='m'+tid+version
                receive(tid,message,None)
        self.addCleanup(patch.stopall)
        patch('app.gmail_batch.read_many',side_effect=batch).start()

    def test_retry_only_missing_then_catch_up_new_version_from_original_high_water(self):
        archive=mail_sync.store()
        archive.update_state(phase='recent',recovery_required=True)
        self.gmail.archive_sync_page=lambda query,token:mail_sync.sync_page(self.remote,query,token)
        self.gmail.archive_history_changes=lambda base,token:mail_sync.changes(self.remote,base,token)
        self.gmail.archive_retry_one=MagicMock()
        self.api.history.return_value.list.return_value.execute.return_value={
            'historyId':'155','history':[{'id':'155','messagesAdded':[{'message':{'threadId':'a'}}]}]}
        asyncio.run(mail_sync.tick(force=True))
        state=archive.state()
        self.assertEqual(state['initial_history'],'100')
        self.assertEqual(state['error'],'gmail_rate_limited')
        self.assertEqual(archive.get('a')['turns'][-1]['id'],'ma111')
        self.versions['a']='155'
        self.gmail.get_profile=lambda:{'emailAddress':self.remote.support_email,'historyId':'155'}
        with patch('time.time',return_value=state['next_sync']+1):
            asyncio.run(mail_sync.tick(force=True))
            self.assertEqual(self.calls,[['a','b'],['b']])
            self.assertEqual(archive.state()['history_id'],'100')
            asyncio.run(mail_sync.tick())
        self.api.history.return_value.list.assert_called_once_with(
            userId='me',startHistoryId='100',pageToken=None,maxResults=20)
        self.assertEqual(self.calls,[['a','b'],['b'],['a']])
        self.assertEqual(archive.get('a')['turns'][-1]['id'],'ma155')
        self.assertEqual(archive.state()['history_id'],'155')
        self.gmail.archive_retry_one.assert_not_called()

    def test_scope_and_mirror_boundaries(self):
        archive=mail_sync.store()
        from googleapiclient.errors import HttpError
        for boundary in ('new query','new token','new sweep','new stage','missing mirror','other mailbox'):
            with self.subTest(boundary=boundary):
                self.fail=True
                with self.assertRaises(HttpError):mail_sync.sync_page(self.remote,'after:10')
                self.versions['a']=str(int(self.versions['a'])+1)
                marker=mail_sync.stage.set('older' if boundary=='new stage' else 'recent')
                if boundary=='new sweep':archive.update_state(initial_history=self.versions['a'])
                if boundary=='missing mirror':archive.remove('a')
                other=mail_sync.MailArchive(archive.path,'elsewhere@example.invalid') if boundary=='other mailbox' else archive
                try:
                    with patch('app.mail_sync.store',return_value=other):
                        result=mail_sync.sync_page(self.remote,'after:20' if boundary=='new query' else 'after:10',
                                                  'page-2' if boundary=='new token' else '')
                finally:mail_sync.stage.reset(marker)
                self.assertEqual(self.calls[-1],['a','b'])
                self.assertEqual(result['thread_ids'],['a','b'])
                mail_sync.sync_page(self.remote,'after:10')

    def test_new_list_revision_wins_and_next_visit_has_no_receipts(self):
        from googleapiclient.errors import HttpError
        with self.assertRaises(HttpError):mail_sync.sync_page(self.remote,'q')
        self.versions['a']='155'
        self.listing['threads'][0]['historyId']='155'
        mail_sync.sync_page(self.remote,'q')
        del self.listing['threads'][0]['historyId']
        mail_sync.sync_page(self.remote,'q')
        self.assertEqual(self.calls,[['a','b'],['a','b'],['a','b']])

    def test_resumed_and_version_skipped_ids_both_count_as_listed_during_recovery(self):
        from googleapiclient.errors import HttpError
        with self.assertRaises(HttpError):mail_sync.sync_page(self.remote,'q')
        c=raw('c','Mirror at listed revision')
        mail_sync.save_raw(self.remote,c)
        self.listing['threads'].append({'id':'c','historyId':c['historyId']})
        result=mail_sync.sync_page(self.remote,'q')
        self.assertEqual(self.calls,[['a','b'],['b']])
        self.assertEqual(result['count'],2)
        self.assertEqual(result['thread_ids'],['a','b','c'])

    def test_label_only_uses_minimal_and_preserves_archived_payload(self):
        from app import gmail_batch
        from app.review_attachments import mirrored_thread
        original=raw('a','fixture')
        mail_sync.save_raw(self.remote,original)
        self.api.history.return_value.list.return_value.execute.return_value={
            'historyId':'112','history':[{'id':'112','messages':[{'id':'ma','threadId':'a'}],
                'labelsAdded':[{'message':{'id':'ma','threadId':'a'},'labelIds':['STARRED']}]}]}
        fields={'id':'a','historyId':'112','messages':[{'id':'ma','labelIds':['INBOX','STARRED']}]}
        self.api.threads.return_value.get.return_value=fields
        def run(client,items,make,receive):
            for item in items:receive(item['id'],make(item),None)
        with patch.object(gmail_batch,'read_many',side_effect=run):
            result=mail_sync.changes(self.remote,'111')
        self.api.threads.return_value.get.assert_called_once_with(userId='me',id='a',format='minimal',fields='id,historyId,messages(id,labelIds)')
        self.assertEqual(result['history_id'],'112')
        saved=mirrored_thread(self.remote.support_email,'a','112')
        self.assertEqual(saved['messages'][0]['payload'],original['messages'][0]['payload'])
        self.assertIn('STARRED',saved['messages'][0]['labelIds'])

    def test_deleted_thread_receipt_survives_partial_failure_and_reopen(self):
        from googleapiclient.errors import HttpError
        from httplib2 import Response
        self.api.history.return_value.list.return_value.execute.return_value={
            'historyId':'115','history':[{'id':'115','messagesDeleted':[{'message':{'threadId':'a'}}],
                                          'messagesAdded':[{'message':{'threadId':'b'}}]}]}
        calls=[]
        def batch(client,items,make,receive):
            calls.append([i['id'] for i in items])
            if len(calls)==1:
                receive('a',None,HttpError(Response({'status':'404'}),b'{}'))
                raise TimeoutError('fixture')
            receive('b',raw('b','new fixture'),None)
        with patch('app.gmail_batch.read_many',side_effect=batch):
            with self.assertRaises(TimeoutError):mail_sync.changes(self.remote,'110')
            self.assertNotEqual(mail_sync.store().state().get('history_id'),'115')
            self.assertEqual(mail_sync.changes(self.remote,'110')['history_id'],'115')
        self.assertEqual(calls,[['a','b'],['b']])
