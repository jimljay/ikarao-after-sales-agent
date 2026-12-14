import asyncio
import time
import unittest
from unittest.mock import patch, MagicMock
from googleapiclient.errors import HttpError
from httplib2 import Response
import test_workbench as wb
import test_api
from test_mailbox_workflow import thread, message
from app import review_routes as rr, feature_routes as fr, mailbox_workflow as mw
from app.review_archive import ReviewArchive
from app.mail_sync import store


class DraftLookup(unittest.TestCase):
    ready=wb.TestWorkbench.ready
    setUp=wb.TestWorkbench.setUp
    tearDown=wb.TestWorkbench.tearDown

    def test_scoped_pointer_and_shared_read_only_verification(self):
        self.data.update(latest_rfc_id='<m@test>',parent_rfc_id='<m@test>',
            turns=[dict(id='m',sender='buyer@example.test',body='Help',role='customer')])
        store().save(self.data,dict(reply_state='pending',latest_customer_message_id='m'),[])
        archive=rr.archive()
        archive.event('t1','r1','generated',dict(parent_message_id='m',draft_reply='A previously generated response.'))
        self.assertIsNone(ReviewArchive(archive.path,'other@test').draft_hint('t1','m'))
        self.assertIsNone(archive.draft_hint('t1','next'))
        async def check():
            gate=asyncio.Event()
            async def read(method,did):
                self.assertEqual((method,did),('read_review_draft','r1'))
                await gate.wait()
                return {**self.data,'body':'Current Gmail version'}
            with patch.object(rr,'gmail',side_effect=read) as calls,patch.object(rr,'start_selected_job') as start:
                rows=await asyncio.gather(*(rr.prepare_reply('t1',rr.AutoDraftConsent(confirmed=True)) for _ in range(4)))
                self.assertTrue(all(r['verification_required'] and r['provisional']['source']=='generated' and r['job_id'] is None for r in rows))
                verify=asyncio.create_task(rr.verified_draft('t1','m'))
                await asyncio.sleep(.05)
                gate.set()
                self.assertEqual((await verify)['draft']['body'],'Current Gmail version')
                calls.assert_awaited_once()
                start.assert_not_called()
        asyncio.run(check())
        self.runner.process_ticket.assert_not_called()
        archive.event('t1','r1','sent',{})
        self.assertIsNone(archive.draft_hint('t1','m'))

    def test_exact_parent_index_preserves_supplement_state(self):
        parent='<reply@example.com>'
        raw=thread(message('client'),message('reply',labels=('SENT',)),
                   message('dmsg',labels=('DRAFT',),**{'In-Reply-To':parent}))
        summary=mw.classify_thread(raw,'support@ikarao.com')
        self.assertTrue(summary['has_supplement_draft'])
        store().save(self.data,summary,[])
        r=self.client.post('/review/mailbox/visible',headers=test_api.HEADERS,json={'thread_ids':['t1','t1','missing']})
        self.assertEqual(r.json()['missing'],['missing'])
        self.assertEqual(len(r.json()['items']),1)
        self.assertNotIn('turns',r.json()['items'][0])
        client=MagicMock(support_email='support@ikarao.com')
        api=client.service.users.return_value
        api.threads.return_value.get.return_value.execute.return_value=raw
        listing=api.drafts.return_value.list
        listing.return_value.execute.return_value={'drafts':[{'id':'d','message':{'id':'dmsg'}}]}
        with patch('app.review_mail.read_draft',return_value=dict(id='d',thread_id='t1',parent_rfc_id=parent)) as read:
            for _ in range(2):self.assertEqual(mw.find_agent_draft(client,'t1',parent)['id'],'d')
            self.assertEqual(read.call_count,2)
            listing.assert_called_once()
            self.assertIsNone(mw.find_agent_draft(client,'t1','<different>'))

    def test_followup_404_only(self):
        self.data.update(latest_rfc_id='<out>',parent_rfc_id='<out>',turns=[dict(id='out',is_support=True,body='Reply')])
        s=fr.store()
        old,_=s.new_job('followup:t1',wb.THREAD,'operator','followup','en')
        s.update_job(old['id'],status='complete',result={'draft':self.data})
        def run():
            return self.client.post('/review/threads/t1/followup-draft',headers=test_api.HEADERS,json=dict(confirmed=True,reply_language='en'))
        with patch.object(fr,'launch_job') as launch, patch('app.gmail_quota.time') as clock:
            clock.time.return_value=time.time()
            for code in (403,429,503):
                self.gmail.read_review_draft.side_effect=HttpError(Response({'status':str(code)}),b'{}')
                response=run()
                self.assertGreaterEqual(response.status_code,400)
                launch.assert_not_called()
                if code==429:
                    clock.time.return_value+=int(response.headers['Retry-After'])+1
            self.assertEqual(self.gmail.read_review_draft.call_count,3)
            self.gmail.read_review_draft.side_effect=lambda _:dict(self.data,body='Manually changed')
            self.assertEqual(run().json()['id'],old['id'])
            self.assertEqual(s.job(old['id'])['result']['draft']['body'],'Manually changed')
            self.gmail.read_review_draft.side_effect=HttpError(Response({'status':'404'}),b'{}')
            new=run().json()['id']
            self.assertNotEqual(new,old['id'])
            self.assertEqual(run().json()['id'],new)
            launch.assert_called_once()

    def test_draft_present_thread_not_found_is_not_a_missing_draft(self):
        from app import review_mail
        import base64
        client=MagicMock()
        api=client.service.users.return_value
        api.drafts.return_value.get.return_value.execute.return_value=dict(id='d',message=dict(threadId='t',raw=base64.urlsafe_b64encode(b'Subject: test\n\nBody').decode()))
        api.threads.return_value.get.return_value.execute.side_effect=HttpError(Response({'status':'404'}),b'{}')
        with self.assertRaises(review_mail.ReviewConflict):
            review_mail.read_draft(client,'d')
