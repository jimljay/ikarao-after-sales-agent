"""Offline incremental queue, private mirror and authenticated reading regressions."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from app import chinese_reading as reading, mail_sync, main, review_routes
from app.mail_archive import MailArchive, CUTOFF_MS
import test_inbound_drafts
import test_mailboxes_backend
import test_workbench


def answer(**kwargs):
    assert kwargs['tools'] == [] and kwargs['attachments'] == []
    payload = json.loads(kwargs['user_prompt'])
    value = ({'translation':'请在周五前回复。\n\n我的麦克风断音。'} if payload['mode'] == 'translation' else
             {'intent_label':'麦克风断音', 'request':'请协助检查麦克风', 'facts':['麦克风断音'],
              'deadline':'周五前', 'deadline_quote':'by Friday'})
    return SimpleNamespace(raw_text=json.dumps(value))


def customer(mid, body, **fields):
    return {'id':mid, 'received_ms':CUTOFF_MS+10000, 'role':'customer',
            'sender':'example@example.test','subject':'Help', 'body':body, **fields}


def seed(archive, turns, *, state='pending', thread='t1'):
    summary = {'reply_state':state, 'latest_customer_message_id':turns[-1]['id']}
    archive.save({'thread_id':thread,'subject':'Help','turns':turns},summary,[])


class Incremental(unittest.TestCase):
    ready = test_inbound_drafts.InboundDrafts.ready
    setUp = test_inbound_drafts.InboundDrafts.setUp
    tearDown = test_inbound_drafts.InboundDrafts.tearDown
    ingest = test_inbound_drafts.InboundDrafts.ingest

    def test_gmail_tick_enqueues_only_summary_and_reopen_reuses_it(self):
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            self.ops.configure_auto_scan(self.settings.support_email, False, 300, 5)
            self.ingest()
            provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=answer))
            archive = mail_sync.store()
            self.assertTrue(asyncio.run(reading.process(archive, self.settings, provider)))
            persisted = MailArchive(archive.path, archive.mailbox)
            view = persisted.get('t1')
            entry = reading.source(view, archive.mailbox, 't1', 'mt1')
            self.assertEqual(reading.lookup(persisted,entry,'summary')['status'],'ready')
            self.assertEqual(reading.lookup(persisted,entry,'translation')['status'],'missing')
            for _ in range(2):
                persisted.update_state(inbound_arrivals=[('t1','mt1')])
                self.assertFalse(asyncio.run(reading.process(persisted,self.settings,provider)))
            provider.generate_with_tools.assert_awaited_once()
            self.assertFalse(self.gmail.created)


class ReadingAPI(unittest.TestCase):
    ready = test_workbench.TestWorkbench.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    origin = 'http://localhost'

    def test_history_switch_source_revision_and_manual_retry(self):
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'), patch.object(
                main,'_settings',replace(self.settings,llm_api_key='fake-provider')):
            archive = mail_sync.store()
            seed(archive, [
                customer('first','The microphone cuts out. Please reply by Friday.\n\n'
                         'On Mon someone wrote:\nRefund within 48 hours today.'),
                customer('second','The new speaker is fine.'),
                customer('sent','New message from the team.',is_support=True),
            ])
            users = review_routes.users()
            users.setup(users.grant_setup(),'reader','Reader','testing')
            client = TestClient(main.app,base_url=self.origin,headers={'origin':self.origin})
            old = '/review/threads/t1/messages/first/chinese-reading'
            second = old.replace('/first/','/second/')
            self.assertIn(client.get(old).status_code,(401,403))
            self.assertEqual(client.post('/review/connect',json={'username':'reader','password':'testing'}).status_code,200)
            self.assertEqual(client.get(old).json()['status'],'missing')
            self.assertEqual(client.get(old.replace('/first/','/sent/')).status_code,404)
            with patch('app.review_routes.fill_mirror', side_effect=AssertionError('unexpected Gmail read')):
                self.assertEqual(client.get(old.replace('/t1/','/wrong/')).status_code,404)
                for _ in range(2):
                    self.assertEqual(client.post(old).json()['status'],'pending')
                provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=answer))
                self.assertTrue(asyncio.run(reading.process(archive,main.get_settings(),provider)))
                self.assertNotIn('48 hours',provider.generate_with_tools.await_args.kwargs['user_prompt'])
                result = client.get(old).json()
                self.assertEqual(result['summary']['deadline'],'周五前')
                self.assertEqual(result['intent_label'],'麦克风断音')
                self.assertEqual(client.get(second).json()['status'],'missing')
                detail = client.get('/review/threads/t1').json()['turns']
                self.assertEqual(detail[0]['intent_label_zh'],'麦克风断音')
                self.assertFalse(detail[-1]['chinese_reading_eligible'])
                translation = old+'?mode=translation'
                self.assertEqual(client.get(translation).json()['status'],'missing')
                self.assertFalse(asyncio.run(reading.process(archive,main.get_settings(),provider)))
                self.assertEqual(client.post(translation).json()['status'],'pending')
                failing = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=TimeoutError))
                self.assertTrue(asyncio.run(reading.process(archive,main.get_settings(),failing)))
                self.assertEqual(client.get(translation).json()['status'],'failed')
                self.assertEqual(client.post(translation).json()['status'],'pending')
                self.assertTrue(asyncio.run(reading.process(archive,main.get_settings(),provider)))
                self.assertIn('麦克风',client.get(translation).json()['translation'])
                self.assertEqual(client.post(old).json()['status'],'ready')
                self.assertEqual(provider.generate_with_tools.await_count,2)
                seed(archive,[customer('first','I have a different question.')])
                replaced = client.get(old).json()
                self.assertEqual(replaced['status'],'missing')
                self.assertNotEqual(result['source_revision'],replaced['source_revision'])

    def test_application_worker_completes_after_start_without_gmail(self):
        async def idle():
            await asyncio.Event().wait()

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'))
            stack.enter_context(patch.object(main,'_settings',replace(
                self.settings,llm_api_key='fake-provider',worker_enabled=True)))
            for target in ('app.main.worker_loop','app.main.automatic_scan_loop',
                           'app.mail_sync.loop','app.customer_profiles.loop',
                           'app.stability.maintenance','app.ticket_triage_worker.loop'):
                stack.enter_context(patch(target,idle))
            provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=answer))
            stack.enter_context(patch('app.llm_providers.build_llm_provider',return_value=provider))
            stack.enter_context(patch('app.main.gmail_call',side_effect=AssertionError('unexpected Gmail')))
            archive = mail_sync.store()
            seed(archive,[customer('m1','Microphone cuts out. Please reply by Friday.')])
            archive.update_state(inbound_arrivals=[('t1','m1')])
            entry = reading.source(archive.get('t1'),archive.mailbox,'t1','m1')
            with TestClient(main.app):
                for _ in range(40):
                    if reading.lookup(archive,entry,'summary')['status']=='ready':
                        break
                    time.sleep(.1)
                self.assertEqual(reading.lookup(archive,entry,'summary')['status'],'ready')
            provider.generate_with_tools.assert_awaited_once()

    def test_old_bookkeeping_and_passive_receipt_are_not_customer_content(self):
        archive = mail_sync.store()
        seed(archive,[customer('m1','I am out of the office.',subject='Auto reply: Your message')])
        view = archive.get('t1',include_state=True)
        self.assertIsNone(reading.source(view,archive.mailbox,'t1','m1'))
        self.assertEqual(reading.source(
            {'thread_id':'t1','turns':[customer('m2','> quoted text entirely')]},
            archive.mailbox,'t1','m2').text,'')

    def test_late_worker_lease_does_not_replace_new_identity_revision(self):
        archive = mail_sync.store()
        seed(archive,[customer('m1','The microphone cuts out.')])
        entry = reading.source(archive.get('t1'), archive.mailbox,'t1','m1')
        reading.schedule(archive,entry,'summary')
        original = reading.claim(archive)
        self.assertIsNone(reading.claim(archive))
        seed(archive,[customer('m1','I have a shipping question.')])
        changed = reading.source(archive.get('t1'), archive.mailbox,'t1','m1')
        reading.schedule(archive,changed,'summary')
        self.assertFalse(reading.finish(archive,original,entry,'ready',{'intent_label':'麦克风断音'}))
        self.assertEqual(reading.lookup(archive,changed,'summary')['status'],'pending')
        archive.remove('t1')
        self.assertIsNone(reading.claim(archive))


class MailboxBoundary(unittest.TestCase):
    ready = test_mailboxes_backend.Mailboxes.ready
    setUp = test_mailboxes_backend.Mailboxes.setUp
    tearDown = test_mailboxes_backend.Mailboxes.tearDown
    login = test_mailboxes_backend.Mailboxes.login
    h = test_mailboxes_backend.Mailboxes.h
    start = test_mailboxes_backend.Mailboxes.start
    add = test_mailboxes_backend.Mailboxes.add
    change = test_mailboxes_backend.Mailboxes.change

    def test_same_message_ids_stay_in_each_authorized_box(self):
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            self.add()
            first = mail_sync.store()
            second = MailArchive(first.path,'second@example.test')
            for archive, text in ((first,'First inbox text'),(second,'Second inbox text')):
                seed(archive,[customer('m1',text)])
                entry = reading.source(archive.get('t1'),archive.mailbox,'t1','m1')
                reading.schedule(archive,entry,'summary')
                reading.finish(archive,reading.claim(archive),entry,'ready', {'intent_label':text})
            route = '/review/threads/t1/messages/m1/chinese-reading'
            self.assertEqual(self.admin.get(route,headers=self.h(self.first)).json()['intent_label'],'First inbox text')
            self.assertEqual(self.admin.get(route,headers=self.h()).json()['intent_label'],'Second inbox text')
            self.assertIn(self.staff.get(route,headers=self.h()).status_code,(403,409))
            self.assertEqual(self.admin.get(route,headers={**self.h(),'X-Workbench-Actor':'stale'}).status_code,403)
