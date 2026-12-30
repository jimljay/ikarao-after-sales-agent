"""Offline incremental queue, private mirror and authenticated reading regressions."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import chinese_reading as reading, document_reading, mail_sync, main, review_routes
from app.mail_archive import MailArchive, CUTOFF_MS
import test_api
import test_inbound_drafts
import test_mailboxes_backend
import test_workbench


def summary(**changes):
    return {**dict(status_summary='客户询问如何解决断音。', timeline=[
        dict(date='12/28', role='customer', summary='反馈麦克风断音。')],
        collected=['Shell S2'], commitments=[], missing_items=['视频'], open_questions=[],
        deadline='周五前', deadline_quote='by Friday'), **changes}


def answer(**kwargs):
    assert kwargs['tools'] == [] and kwargs['attachments'] == []
    payload = json.loads(kwargs['user_prompt'])
    if payload['mode'] == reading.THREAD_MODE:
        assert kwargs['system_instruction'] == reading.THREAD_PROMPT
        return SimpleNamespace(raw_text=json.dumps(summary()))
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


class ThreadReading(unittest.TestCase):
    def source(self, turns, **extra):
        return reading.thread_source(dict(thread_id='t', turns=turns, **extra), 'support@example.test', 't')

    def test_roles_attachments_signatures_and_revision(self):
        first = customer('1', 'Help\n> old text\nSent from my Phone', received_ms=1)
        reply = customer('2', 'Please check\nBest regards,\nIkarao Team\nOn Tue Alex wrote:\nold',
                         is_support=True, received_ms=2)
        last = customer('3', 'Still broken\n-- \nMy name', received_ms=3)
        turns = [last, reply, first, customer('4','draft',is_draft=True), customer('5','draft',role='draft'),
                 customer('6','system',role='system'), customer('7','I am away.',subject='Auto reply: Help')]
        files = [dict(message_id='1', status='failed', text='failed'),
                 dict(message_id='3', status='read', text='SN: ABC123', binary=b'ignored'),
                 dict(message_id='2', status='ready', summary='receipt', text='raw'),
                 dict(message_id='99', status='read', text='other'),
                 dict(message_id='1', status='read', text='data:image/png;base64,AAAA')]
        entry = self.source(turns, attachment_readings=files)
        self.assertEqual((entry.turn_count,entry.customer_turns,entry.support_turns), (3,2,1))
        self.assertEqual([t['role'] for t in entry.turns], ['customer','support','customer'])
        self.assertEqual(entry.text_for_grounding, 'Help\nPlease check\nreceipt\nStill broken\nSN: ABC123')
        self.assertFalse(entry.truncated)
        self.assertEqual(entry, self.source([first,reply,last],attachment_readings=files))
        self.assertNotEqual(entry.revision, self.source(turns).revision)
        self.assertEqual(len({self.source([first, reply, last][:i]).revision for i in (1,2,3)}),3)
        self.assertIsNone(self.source([reply,customer('m','> old')]))
        self.assertIsNone(self.source(turns, reply_state='notice'))
        self.assertIsNone(reading.thread_source(None, 'support', 't'))
        self.assertIsNone(reading.thread_source({'thread_id':'other','turns':turns}, 'support', 't'))

    def test_long_conversation_preserves_middle_and_all_attachment_evidence(self):
        turns = [customer(str(i),'body '+str(i)) for i in range(15)]
        entry = self.source(turns)
        self.assertFalse(entry.truncated)
        self.assertEqual(entry.turn_count,15)
        self.assertEqual([t['id'] for t in entry.turns],list(map(str,range(15))))
        turns[1]['body']='changed in middle of the conversation'
        self.assertNotEqual(entry.revision,self.source(turns).revision)
        for index in (0,-1):
            with self.subTest(index=index):
                large = [customer('a','opening'),customer('b','recent')]
                large[index]['body'] += '字'*30000
                entry = self.source(large)
                self.assertFalse(entry.truncated)
                self.assertGreater(len(entry.text_for_grounding),reading.MAX_THREAD_BODY)
                self.assertIn('opening',entry.text_for_grounding)
                self.assertIn('recent',entry.text_for_grounding)
        files = [dict(message_id='0',status='read',text=('字 '*400)) for _ in range(5)]
        self.assertEqual([len(s) for s in self.source(turns,attachment_readings=files).turns[0]['attachments']],
                         [799]*5)

    def test_fenced_json_and_deadline_within_one_evidence_segment(self):
        entry = self.source([customer('1','Reply by'),customer('2','Friday before')],
                            attachment_readings=[dict(message_id='2',status='read',text='noon on'),
                                                 dict(message_id='2',status='read',text='Monday by Friday')])
        fence = '```'
        for language in ('json','JSON',''):
            raw = f'{fence}{language}\n{json.dumps(summary())}\n{fence}'
            self.assertEqual(reading.parse_thread_summary(raw, entry),summary())
        with self.assertRaises(ValueError):
            reading.parse_thread_summary('comment\n'+raw, entry)
        for quote in ('Reply by Friday','before noon','on Monday'):
            with self.subTest(quote=quote):
                parsed = reading.parse_thread_summary(json.dumps(summary(deadline_quote=quote)),entry)
                self.assertEqual((parsed['deadline'],parsed['deadline_quote']),('',''))

    def test_strict_schema_and_grounded_deadline(self):
        entry = self.source([customer('m','Reply BY\n  FRIDAY\n> by Sunday')])
        parse = lambda **changes: reading.parse_thread_summary(json.dumps(summary(**changes)), entry)
        literal = '<img src=x onerror=alert(1)>'
        self.assertEqual(parse(status_summary=literal)['status_summary'],literal)
        self.assertEqual(parse()['deadline'],'周五前')
        for quote in ('', '   ', 'by Sunday', 'by tomorrow'):
            self.assertEqual(parse(deadline_quote=quote)['deadline'],'')
        item = summary()['timeline'][0]
        for bad in [dict(status_summary=' '),dict(status_summary='x'*241),dict(timeline=[]),
                    dict(timeline=[item]*13),dict(timeline=[dict(item,role='draft')]),
                    dict(timeline=[dict(item,date='x'*25)]),dict(timeline=[dict(item,summary='x'*181)]),
                    dict(collected=[1]),dict(collected=['x']*9),dict(commitments=['x'*121]),
                    dict(missing_items=['x']*7),dict(open_questions='?'),dict(deadline_quote='x'*161),
                    dict(deadline='x'*101), dict(extra=True)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(**bad)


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
            self.assertEqual(reading.lookup(persisted,entry,'summary')['status'],'missing')
            thread = reading.thread_source(view, archive.mailbox, 't1')
            self.assertEqual(reading.lookup_thread(persisted,thread)['status'],'ready')
            self.assertEqual(reading.lookup(persisted,entry,'translation')['status'],'missing')
            for _ in range(2):
                persisted.update_state(inbound_arrivals=[('t1','mt1')])
                self.assertFalse(asyncio.run(reading.process(persisted,self.settings,provider)))
            provider.generate_with_tools.assert_awaited_once()
            self.assertFalse(self.gmail.created)

    def test_duplicate_arrival_preserves_bound_lease(self):
        archive = self.archive
        seed(archive, [customer('1', 'Help')])
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            archive.update_state(inbound_arrivals=[('t1','1')])
            job = reading.claim(archive)
            self.assertEqual(job['revision'],reading.archive_thread_source(archive,'t1').revision)
            self.assertTrue(job['lease'])

            def pending_job():
                with archive.connection() as db:
                    return tuple(db.execute("""SELECT lease,attempts,due,status FROM mail_chinese_reading
                        WHERE mailbox=? AND thread_id='t1' AND mode='thread_summary'""",
                        (archive.mailbox,)).fetchone())

            before = pending_job()
            self.assertEqual(before[:2], (job['lease'], 1))
            archive.update_state(inbound_arrivals=[('t1','1')])
            self.assertEqual(pending_job(), before)
            self.assertIsNone(reading.claim(archive))
            entry = reading.archive_thread_source(archive, 't1')
            self.assertTrue(reading.finish(archive, job, entry, 'ready', {'summary':summary()}))
            self.assertEqual(reading.lookup_thread(archive, entry)['status'], 'ready')

    def test_replay_read_error_preserves_bound_lease_and_ready_result(self):
        archive = self.archive
        seed(archive,[customer('1','Help')])
        entry = reading.archive_thread_source(archive,'t1')
        reading.schedule_thread(archive,entry)
        job = reading.claim(archive)
        self.assertEqual(job['revision'],entry.revision)

        def snapshot():
            with archive.connection() as db:
                return dict(db.execute("SELECT * FROM mail_chinese_reading WHERE thread_id='t1'").fetchone())

        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            before = snapshot()
            self.assertEqual((before['lease'],before['attempts']),(job['lease'],1))
            for method in ('get','message_readings'):
                with patch.object(archive, method, side_effect=OSError) as failed:
                    archive.update_state(inbound_arrivals=[('t1','1')])
                    failed.assert_called_once()
                self.assertEqual(snapshot(),before)
                self.assertIsNone(reading.claim(archive))
            self.assertTrue(reading.finish(archive,job,entry,'ready',{'summary':summary()}))
            ready = snapshot()
            with patch.object(archive,'message_readings',side_effect=OSError):
                archive.update_state(inbound_arrivals=[('t1','1')])
            self.assertEqual(snapshot(),ready)

    def test_arrivals_replace_completed_results_and_deduplicate_each_revision(self):
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            def replay(**kwargs):
                mid = json.loads(kwargs['user_prompt'])['turns'][-1]['id']
                self.archive.update_state(inbound_arrivals=[('t1',mid)])
                return answer(**kwargs)
            provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=replay))
            turns = []
            for i in range(1,4):
                mid = str(i)
                turns.append(customer(mid,'turn '+mid,is_support=i==2))
                seed(self.archive,turns)
                self.archive.update_state(inbound_arrivals=[('t1',mid)]*2)
                entry = reading.archive_thread_source(self.archive,'t1')
                self.assertEqual(reading.lookup_thread(self.archive,entry)['status'],'pending')
                self.assertTrue(asyncio.run(reading.process(self.archive,self.settings,provider)))
                self.assertEqual(reading.lookup_thread(self.archive,entry)['status'],'ready')
                self.archive.update_state(inbound_arrivals=[('t1',mid)])
                self.assertFalse(asyncio.run(reading.process(self.archive,self.settings,provider)))
                self.assertEqual(provider.generate_with_tools.await_count,i)
                payload = json.loads(provider.generate_with_tools.await_args.kwargs['user_prompt'])
                self.assertEqual([turn['id'] for turn in payload['turns']],[mid])
                self.assertEqual(bool(payload.get('previous_summary')),i > 1)

    def test_support_change_while_generating_rechecks_revision_and_retries_once(self):
        archive = self.archive
        first = customer('1','Help')
        seed(archive,[first])
        original = reading.archive_thread_source(archive,'t1')
        reading.schedule_thread(archive,original)
        def replied(**kwargs):
            seed(archive,[first,customer('2','We will check.',role='support')],state='replied')
            return answer(**kwargs)
        provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=replied))
        self.assertTrue(asyncio.run(reading.process(archive,self.settings,provider)))
        current = reading.archive_thread_source(archive,'t1')
        self.assertEqual(reading.lookup_thread(archive,original)['status'],'missing')
        self.assertEqual(reading.lookup_thread(archive,current)['status'],'pending')
        self.assertTrue(asyncio.run(reading.process(archive,self.settings,provider)))
        self.assertEqual(reading.lookup_thread(archive,current)['status'],'ready')
        self.assertFalse(asyncio.run(reading.process(archive,self.settings,provider)))
        self.assertEqual(provider.generate_with_tools.await_count,2)

    def test_thread_jobs_precede_legacy_queue_and_late_result_is_fenced(self):
        archive = self.archive
        seed(archive,[customer('1','Help')])
        with archive.connection() as db:
            db.executemany("""INSERT INTO mail_chinese_reading (mailbox,thread_id,message_id,mode,priority)
                           VALUES (?,'old',?,'summary',1)""", ((archive.mailbox,str(i)) for i in range(12900)))
        with patch.dict(os.environ, MAIL_CHINESE_READING_ENABLED='true'):
            archive.update_state(inbound_arrivals=[('t1','1')])
            def changed(**kwargs):
                seed(archive,[customer('1','Help'), customer('2','Follow up')])
                archive.update_state(inbound_arrivals=[('t1','2')])
                return answer(**kwargs)
            provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=changed))
            self.assertFalse(asyncio.run(reading.process(archive,self.settings,provider)))
            provider.generate_with_tools.assert_awaited_once()
            job = reading.claim(archive)
            self.assertEqual((job['mode'],job['message_id'],job['attempts']),('thread_summary','__thread__',1))
            self.assertEqual(reading.claim(archive)['mode'],'summary')


class ReadingAPI(unittest.TestCase):
    ready = test_workbench.TestWorkbench.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    origin = 'http://localhost'

    def test_operator_detail_never_exposes_cached_summary(self):
        with patch.dict(os.environ,MAIL_CHINESE_READING_ENABLED='true'):
            archive = mail_sync.store()
            seed(archive,[customer('m1','Help')])
            entry = reading.archive_thread_source(archive,'t1')
            reading.schedule_thread(archive,entry)
            self.assertTrue(reading.finish(archive,reading.claim(archive),entry,'ready',{'summary':summary()}))
            self.assertEqual(reading.lookup_thread(archive,entry)['status'],'ready')
            with patch.object(reading,'lookup_thread',wraps=reading.lookup_thread) as lookup:
                for suffix in ('','?message_id=m1'):
                    result = self.client.get('/review/threads/t1'+suffix,headers=test_api.HEADERS)
                    self.assertEqual(result.status_code,200)
                    self.assertEqual(result.json()['thread_reading'],{'eligible':False})
                lookup.assert_not_called()

    def test_get_summary_does_not_create_or_migrate_mirror(self):
        users = review_routes.users()
        users.setup(users.grant_setup(),'reader','Reader','testing')
        client = TestClient(main.app,base_url=self.origin,headers={'origin':self.origin})
        self.assertEqual(client.post('/review/connect',json={'username':'reader','password':'testing'}).status_code,200)
        uri = '/review/threads/t1/thread-summary'
        path = Path(self.tmp.name)/'absent.db'
        with patch.dict(os.environ,MAIL_CHINESE_READING_ENABLED='true',MAIL_ARCHIVE_DB_PATH=str(path)):
            self.assertEqual(client.get(uri).status_code,404)
            self.assertFalse(path.exists())
            archive = mail_sync.store()
            seed(archive,[customer('m1','Help')])
            with patch.object(MailArchive,'_migrate_notices',side_effect=AssertionError('writable mirror')):
                self.assertEqual(client.get(uri).json()['status'],'missing')

    def test_stopped_legacy_backfill_is_missing_but_explicit_job_can_run(self):
        archive = mail_sync.store()
        seed(archive,[customer('m1','Help')])
        entry = reading.source(archive.get('t1'),archive.mailbox,'t1','m1')
        with archive.connection() as db:
            db.execute("""INSERT INTO mail_chinese_reading(mailbox,thread_id,message_id,mode,revision,priority)
                          VALUES (?,'t1','m1','summary',?,-2)""",(archive.mailbox,entry.revision))
        self.assertEqual(reading.lookup(archive,entry,'summary'),{'status':'missing'})
        self.assertIsNone(reading.claim(archive))
        self.assertEqual(reading.schedule(archive,entry,'summary'),{'status':'pending'})
        self.assertEqual(reading.claim(archive)['priority'],1)

    def test_authenticated_history_on_demand_and_cached_decoration(self):
        uri = '/review/threads/t1/thread-summary'
        with patch.dict(os.environ, MAIL_STORED_TEXT_ENABLED='true', MAIL_CHINESE_READING_ENABLED='true'):
            archive = mail_sync.store()
            turns = [customer('first','Please reply by Friday.'),customer('second','Checking.',role='support')]
            seed(archive,turns,state='replied')
            archive.save_message_reading('t1',document_reading.ENGINE,
                dict(message_id='first',index=0,filename='test.txt',status='read',text='SN: S123'))
            client = TestClient(main.app,base_url=self.origin,headers={'origin':self.origin})
            for method in (client.get,client.post):
                self.assertIn(method(uri).status_code,(401,403))
                self.assertEqual(method(uri,headers=test_api.HEADERS).status_code,403)
            users = review_routes.users()
            users.setup(users.grant_setup(),'reader','Reader','testing')
            self.assertEqual(client.post('/review/connect',json={'username':'reader','password':'testing'}).status_code,200)
            self.assertEqual(client.get(uri.replace('t1','absent')).status_code,404)
            seed(archive,turns,state='notice',thread='notice')
            self.assertEqual(client.post(uri.replace('t1','notice')).status_code,404)
            self.assertEqual(client.get('/review/threads/notice').json()['thread_reading'],{'eligible':False})
            for _ in range(2):
                missing = client.get(uri).json()
                self.assertEqual(missing['status'],'missing')
                self.assertEqual(client.get('/review/threads/t1').json()['thread_reading']['status'],'missing')
            with archive.connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM mail_chinese_reading').fetchone()[0],0)
            for _ in range(2):
                self.assertEqual(client.post(uri).json()['status'],'pending')
            provider = SimpleNamespace(generate_with_tools=AsyncMock(side_effect=answer))
            self.assertTrue(asyncio.run(reading.process(archive,self.settings,provider)))
            self.assertIn('SN: S123',provider.generate_with_tools.await_args.kwargs['user_prompt'])
            result = client.get(uri).json()
            self.assertEqual(result['mode'],'thread_summary')
            self.assertEqual(result['summary'],summary())
            self.assertEqual(result['source_revision'],missing['source_revision'])
            self.assertEqual((result['turn_count'],result['customer_turns'],result['support_turns']),(2,1,1))
            self.assertEqual(client.post(uri).json(),result)
            cached = client.get('/review/threads/t1?message_id=first').json()['thread_reading']
            self.assertTrue(cached['eligible'])
            self.assertEqual(cached['status'],'ready')
            self.assertEqual(cached['source_revision'],result['source_revision'])
            self.assertEqual(cached['summary'],summary())
            self.assertFalse(asyncio.run(reading.process(archive,self.settings,provider)))
            for suffix in ('','?message_id=first'):
                with patch.object(reading,'lookup_thread',wraps=reading.lookup_thread) as lookup:
                    def revoked():
                        if lookup.called:
                            raise HTTPException(403,'revoked')
                    with patch('app.mailboxes.recheck',side_effect=revoked):
                        self.assertEqual(client.get('/review/threads/t1'+suffix).status_code,403)
            with patch.object(reading,'lookup_thread',side_effect=ValueError):
                detail=client.get('/review/threads/t1').json()
                self.assertEqual(detail['turns'][0]['body'],turns[0]['body'])
                self.assertEqual(detail['thread_reading']['status'],'failed')
            seed(archive,[*turns,customer('3','We have checked.',is_support=True)],state='replied')
            updated = client.get(uri).json()
            self.assertEqual(updated['status'],'pending')
            self.assertEqual(updated['previous_summary'],result['summary'])
            self.assertTrue(asyncio.run(reading.process(archive,self.settings,provider)))
            self.assertEqual(client.get(uri).json()['status'],'ready')
            self.assertEqual(provider.generate_with_tools.await_count,2)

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
            entry = reading.archive_thread_source(archive,'t1')
            with TestClient(main.app):
                for _ in range(40):
                    if reading.lookup_thread(archive,entry)['status']=='ready':
                        break
                    time.sleep(.1)
                self.assertEqual(reading.lookup_thread(archive,entry)['status'],'ready')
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
                thread = reading.archive_thread_source(archive,'t1')
                reading.schedule_thread(archive,thread)
                reading.finish(archive,reading.claim(archive),thread,'ready',{'summary':summary(status_summary=text)})
            route = '/review/threads/t1/messages/m1/chinese-reading'
            self.assertEqual(self.admin.get(route,headers=self.h(self.first)).json()['intent_label'],'First inbox text')
            self.assertEqual(self.admin.get(route,headers=self.h()).json()['intent_label'],'Second inbox text')
            self.assertIn(self.staff.get(route,headers=self.h()).status_code,(403,409))
            self.assertEqual(self.admin.get(route,headers={**self.h(),'X-Workbench-Actor':'stale'}).status_code,403)
            uri = '/review/threads/t1/thread-summary'
            for headers, expected in ((self.h(self.first),'First inbox text'),(self.h(),'Second inbox text')):
                self.assertEqual(self.admin.get(uri,headers=headers).json()['summary']['status_summary'], expected)
            self.assertIn(self.staff.post(uri,headers=self.h()).status_code,(403,409))
            self.assertEqual(self.admin.post(uri,headers={**self.h(),'X-Workbench-Actor':'stale'}).status_code,403)
