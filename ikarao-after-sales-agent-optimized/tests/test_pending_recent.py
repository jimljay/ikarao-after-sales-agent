"""Synthetic archive and fake Gmail responses only."""
import asyncio
import unittest
from unittest.mock import MagicMock, patch

import test_api
import test_workbench
from test_mailbox_workflow import BOX, message, thread
from app import main
from app.email_parser import should_skip_message, thread_notice
from app.gmail_client import GmailServiceClient
from app.mail_archive import CUTOFF_MS
from app.mail_sync import store, save_raw
from app.mailbox_workflow import classify_thread

SUBJECT = 'Your weekly billing statement from Seel'
SENDER = 'Seel <merchant@seel.com>'


class RecentPending(unittest.TestCase):
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    ready = test_api.TestAPI.ready

    def test_legacy_cutoff_ignores_new_activity_and_sorts_by_customer_time(self):
        mirror = store()
        for tid, offset in [('old',-1),('edge',0),('current',1)]:
            turns = [{'id':'customer','received_ms':CUTOFF_MS+offset},
                     {'id':'auto','received_ms':CUTOFF_MS+100-offset,'profile_eligible':False},
                     {'id':'draft','received_ms':CUTOFF_MS+200-offset,'role':'draft'}]
            mirror.save({'thread_id':tid,'subject':'Headset','turns':turns},
                        {'reply_state':'pending','latest_customer_message_id':'customer','has_agent_draft':True},[])
        with mirror.connection() as db:
            db.execute("UPDATE mail_threads SET summary=json_remove(summary,'$.latest_customer_ms')")
        first = mirror.pending_page('', 'ready',limit=1)
        self.assertEqual(first['total'],2)
        self.assertEqual(first['threads'][0]['id'],'current')
        self.assertEqual(first['next_page_token'],f'{CUTOFF_MS+1}:current')
        second = mirror.pending_page('', 'all',(CUTOFF_MS+1,'current'),limit=1)
        self.assertEqual([r['id'] for r in second['threads']],['edge'])
        self.assertEqual(mirror.search('pending')['total'],2)
        self.assertEqual(mirror.search('all',scope='archive')['total'],3)
        old = mirror.get('old')
        old['turns'].append({'id':'followup','received_ms':CUTOFF_MS+300})
        mirror.save(old,{'latest_customer_message_id':'followup','reply_state':'pending','has_agent_draft':False},[])
        self.assertEqual([r['id'] for r in mirror.pending_page('', 'attention')['threads']],['old'])

    def test_old_statement_is_read_only_and_existing_draft_is_preserved(self):
        mirror=store()
        view={'thread_id':'t1','subject':SUBJECT,'turns':[{'sender':SENDER,'id':'m','received_ms':CUTOFF_MS}]}
        mirror.save(view,{'reply_state':'pending','customer':SENDER,'sender':SENDER,'subject':SUBJECT,
                          'has_agent_draft':True},[])
        with mirror.connection() as db:
            db.execute("UPDATE mail_threads SET summary=json_remove(summary,'$.latest_customer_ms')")
            before=tuple(db.execute('SELECT * FROM mail_threads').fetchone())
        for scope in ('recent','archive'):
            for group in ('all','ready','attention'):
                result=self.client.get('/review/mailbox',params={'scope':scope,'draft_filter':group},
                                       headers=test_api.HEADERS)
                self.assertEqual(result.json()['total'],0)
        self.assertEqual(mirror.search('pending')['total'],0)
        self.assertEqual(mirror.search('notice')['total'],1)
        row=mirror.search('all',scope='archive')['threads'][0]
        self.assertEqual(row['reply_state'],'notice')
        self.assertTrue(row['has_agent_draft'])
        with patch('app.review_routes.start_selected_job') as job:
            result=self.client.post('/review/threads/t1/prepare-reply',json={'confirmed':True},headers=test_api.HEADERS)
            self.assertEqual(result.json()['status'],'notice')
            job.assert_not_called()
        with mirror.connection() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM mail_threads').fetchone()),before)
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.gmail.created,[])

    def test_statement_skipped_before_parsing_and_customer_followup_reopens(self):
        notice=message('stmt',SENDER,Subject=SUBJECT)
        notice['internalDate']=str(CUTOFF_MS)
        draft=message('d',BOX,['DRAFT'])
        draft['internalDate']=str(CUTOFF_MS+1)
        raw=thread(notice,draft)
        self.assertIsNone(classify_thread(thread(message('first'),notice,draft),BOX))
        client=MagicMock(support_email=BOX)
        client.service.users.return_value.threads.return_value.get.return_value.execute.return_value=raw
        ctx=GmailServiceClient.fetch_thread_context(client,'t1')
        self.assertEqual(ctx['reason'],'seel_weekly_statement')
        client._parse_parts.assert_not_called()
        self.gmail.contexts['t1']=ctx
        self.assertEqual(asyncio.run(main.handle_thread('t1'))['action'],'skipped')
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.gmail.created,[])
        client._parse_parts.return_value=('Synthetic statement',[])
        save_raw(client,raw)
        self.assertEqual(store().search('notice')['total'],1)
        self.assertEqual(store().pending_page('', 'all')['total'],0)
        reply=message('followup','buyer@example.test',Subject='Fwd: '+SUBJECT)
        reply['internalDate']=str(CUTOFF_MS+2)
        client._parse_parts.return_value=('Can you explain the charge?',[])
        save_raw(client,thread(notice,draft,reply))
        self.assertEqual(store().pending_page('', 'attention')['threads'][0]['latest_customer_message_id'],'followup')
        self.assertFalse(thread_notice(store().get('t1')))
        for sender,subject in [('buyer@example.test',SUBJECT),('merchant@seel.com.fake',SUBJECT),
                               (SENDER,'Customer question about a claim')]:
            self.assertFalse(should_skip_message({'from':sender,'subject':subject},BOX)[0])
