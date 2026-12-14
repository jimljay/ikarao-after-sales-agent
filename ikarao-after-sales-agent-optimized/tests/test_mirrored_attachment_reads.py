"""Request-count assertions for synthetic full-message mirrors, scoped by mailbox."""
import base64
from concurrent.futures import ThreadPoolExecutor
import os
from unittest.mock import MagicMock, patch
import unittest
import test_api
import test_workbench
from app import mail_sync, review_attachments
from app.mail_archive import MailArchive


class MirrorReads(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def install(self, body, store=None):
        store=store or mail_sync.store()
        msg={'id':'m1','threadId':'t1','payload':{'mimeType':'image/jpeg','filename':'photo.jpg','body':body}}
        raw={'id':'t1','historyId':'78','messages':[msg]}
        store.save({**self.data,'thread_id':'t1'},{'reply_state':'pending','customer':'alex@example.com'},[],raw)
        return store

    def test_inline_mirror_zero_network_and_no_duplicate_file(self):
        store=self.install({'data':'cGhvdG8='})
        self.gmail.read_workbench_attachment=MagicMock(side_effect=AssertionError('unexpected Gmail access'))
        path='/review/threads/t1/messages/m1/attachments/0'
        for _ in range(2):
            self.assertEqual(self.client.get(path+'/preview',headers=test_api.HEADERS).json()['kind'],'image')
            self.assertEqual(self.client.get(path,headers=test_api.HEADERS).content,b'photo')
        self.gmail.read_workbench_attachment.assert_not_called()
        foreign=MailArchive(store.path,'other@example.test')
        self.install({'data':'b3RoZXI='},foreign)
        for box,expected in [(store,b'photo'),(foreign,b'other')]:
            value=review_attachments.local_attachment(box.mailbox,'t1','m1',0)
            self.assertEqual(value['data'],expected)
        self.assertIsNone(review_attachments.local_attachment(store.mailbox,'wrong','m1',0))

    def test_reopen_and_recognize_from_real_routes_no_gmail(self):
        from app import document_reading, main
        self.data['turns'][0].update(id='m1',role='customer',attachments=[
            dict(filename='photo.jpg',mime_type='image/jpeg')])
        self.data['latest_customer_message_id']='m1'
        self.install({'data':'cGhvdG8='})
        path='/review/threads/t1'
        with patch.object(main,'gmail_call',side_effect=AssertionError('unexpected Gmail access')) as calls, \
             patch.object(document_reading,'read_document',return_value=dict(
                 kind='image',engine='offline',text='',status='read')):
            for _ in range(3):
                for suffix in ('','/customer-profile','/messages/m1/attachments/0/preview'):
                    r=self.client.get(path+suffix,headers=test_api.HEADERS)
                    self.assertEqual(r.status_code,200,r.text[:150])
                r=self.client.post(path+'/retry-attachments',headers=test_api.HEADERS,json={'confirmed':True})
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.json()['attachment_readings'][0]['status'],'read')
            calls.assert_not_called()

    def test_parallel_preview_and_ocr_fetch_only_binary_once(self):
        store=self.install({'attachmentId':'a','size':5})
        client=MagicMock(support_email=store.mailbox)
        api=client.service.users.return_value.messages.return_value
        binary=api.attachments.return_value.get
        binary.return_value.execute.return_value={'data':base64.urlsafe_b64encode(b'photo').decode()}
        with patch.dict(os.environ,MAIL_ATTACHMENT_CACHE_DIR=self.tmp.name+'/cache'), ThreadPoolExecutor(2) as pool:
            rows=list(pool.map(lambda _:review_attachments.read_attachment(client,'t1','m1',0),range(3)))
        self.assertEqual([r['data'] for r in rows],[b'photo']*3)
        self.assertEqual((api.get.call_count,binary.call_count),(0,1))

    def test_manual_recognition_reuses_inline_bytes_before_gmail_login(self):
        from app import document_reading, main
        import asyncio
        self.install({'data':'cGhvdG8='})
        context=dict(thread_id='t1',attachments=[dict(message_id='m1',index=0,filename='photo.jpg',
                                                      mime_type='image/jpeg')],refresh_image_readings=True)
        with (
            patch.object(main,'gmail_call',side_effect=AssertionError('Gmail should not be initialized')),
            patch.object(document_reading,'read_document',return_value=dict(
                kind='image',engine='offline',text='',status='read')) as reader,
        ):
            result=asyncio.run(document_reading.enrich(context))
        reader.assert_called_once_with(b'photo','photo.jpg','image/jpeg')
        self.assertEqual(result['attachment_readings'][0]['status'],'read')

    def test_sync_skips_only_fully_mirrored_revision(self):
        self.install({'data':'cGhvdG8='})
        stub=MagicMock()
        threads=stub.service.users.return_value.threads.return_value
        threads.list.return_value.execute.return_value={'threads':[{'id':'t1','historyId':'78'}]}
        with patch('app.gmail_batch.read_many') as batch:
            mail_sync.sync_page(stub,'in:inbox')
            self.assertEqual(batch.call_args.args[1],[])
            history=stub.service.users.return_value.history.return_value.list.return_value.execute
            history.return_value={'history':[{'id':'78','messages':[{'threadId':'t1'}]}],'historyId':'78'}
            self.assertEqual(mail_sync.changes(stub,'77')['history_id'],'78')
            self.assertEqual(batch.call_args.args[1],[])
            threads.list.return_value.execute.return_value={'threads':[{'id':'t1','historyId':'79'}]}
            with self.assertRaisesRegex(RuntimeError,'incomplete_gmail_batch'):
                mail_sync.sync_page(stub,'in:inbox')
            self.assertEqual(len(batch.call_args.args[1]),1)
