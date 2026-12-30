"""Durable thread checkpoints with synthetic mail and a strictly local provider."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import chinese_reading as reading, document_reading
from app.mail_archive import MailArchive


def turn(index, body=None, *, role='customer'):
    return dict(id=str(index),received_ms=1000+index,role=role,
                sender='customer@example.test',subject='Synthetic thread',
                body=body if body is not None else 'turn %s' % index)


def save(archive, turns, state='pending', thread='sample'):
    summary = dict(reply_state=state,latest_customer_message_id=turns[-1]['id'])
    archive.save(dict(thread_id=thread,subject='Synthetic thread',turns=turns),summary,[])


def value(marker='ordinary', *, deadline='', quote=''):
    return dict(status_summary=marker,timeline=[dict(date='',role='customer',summary=marker)],
                collected=[],commitments=[],missing_items=[],open_questions=[],
                deadline=deadline, deadline_quote=quote)


class SyntheticProvider:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.interrupt = None

    async def generate_with_tools(self, user_prompt, **kwargs):
        if kwargs['tools'] or kwargs['attachments']:
            raise AssertionError('summary must never invoke tools or real attachments')
        if len(user_prompt)>reading.MAX_THREAD_BODY:
            raise AssertionError('serialized prompt exceeds batch bound')
        payload = json.loads(user_prompt)
        self.calls.append(payload)
        if self.fail:
            raise TimeoutError('synthetic timeout')
        prior = payload.get('previous_summary',{})
        marker = prior.get('status_summary','ordinary')
        if any('MIDDLE-FACT' in p['body'] for p in payload['turns']):
            marker = 'MIDDLE-FACT'
        if self.interrupt:
            interrupt, self.interrupt = self.interrupt, None
            interrupt()
        return SimpleNamespace(raw_text=json.dumps(value(marker)))


class ThreadCheckpoint(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.temp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ,MAIL_CHINESE_READING_ENABLED='true',
                                            MAIL_STORED_TEXT_ENABLED='false'))
        self.path=Path(self.temp)/'archive.db'
        self.archive=MailArchive(self.path,'support@example.test')
        self.provider=SyntheticProvider()

    def source(self, archive=None):
        return reading.archive_thread_source(archive or self.archive,'sample')

    def result(self, archive=None):
        return reading.lookup_thread(archive or self.archive,self.source(archive))

    def process(self, archive=None):
        return asyncio.run(reading.process(archive or self.archive,SimpleNamespace(),self.provider))

    def drain(self, archive=None):
        count=0
        while self.process(archive):
            count+=1
            self.assertLess(count,30)
        return count

    def due(self):
        with self.archive.connection() as db:
            db.execute("UPDATE mail_chinese_reading SET due=0 WHERE mode=?",(reading.THREAD_MODE,))

    def legacy(self, entry):
        with self.archive.connection() as db:
            db.execute("""INSERT INTO mail_chinese_reading
                (mailbox,thread_id,message_id,mode,revision,status,result,due)
                VALUES (?,?,?,?,?,'ready',?,123)""",
                (self.archive.mailbox,entry.thread,entry.message,reading.THREAD_MODE,
                 entry.legacy_revision,json.dumps({'summary':value('legacy')})))

    def test_middle_history_then_only_new_customer_and_support_turns(self):
        original=[turn(i,'MIDDLE-FACT' if i==16 else None) for i in range(34)]
        save(self.archive,original)
        self.assertEqual(reading.schedule_thread(self.archive,self.source())['status'],'pending')
        self.assertGreater(self.drain(),1)
        called=[p['id'] for request in self.provider.calls for p in request['turns']]
        self.assertEqual(called,[str(i) for i in range(34)])
        self.assertEqual(self.result()['summary']['status_summary'],'MIDDLE-FACT')
        self.assertNotIn('previous_summary',self.provider.calls[0])
        self.assertTrue(all('previous_summary' in p for p in self.provider.calls[1:]))
        old=self.result()['summary']
        self.provider.calls.clear()
        reopened=MailArchive(self.path,self.archive.mailbox)
        self.assertEqual(reading.schedule_thread(reopened,self.source(reopened))['summary'],old)
        self.assertFalse(self.process(reopened))
        updated=original+[turn(34),turn(35,role='support')]
        save(reopened,updated,state='replied')
        self.assertEqual(self.result(reopened)['previous_summary'],old)
        self.assertTrue(self.process(reopened))
        sent=self.provider.calls.pop()
        self.assertEqual(sent['previous_summary'],old)
        self.assertEqual([(p['id'],p['role']) for p in sent['turns']],[('34','customer'),('35','support')])
        self.assertEqual(self.result(reopened)['summary']['status_summary'],'MIDDLE-FACT')
        self.assertFalse(self.process(reopened))

    def test_long_message_lossless_retry_resume_and_old_snapshot(self):
        save(self.archive,[turn(0)])
        reading.schedule_thread(self.archive,self.source())
        self.assertTrue(self.process())
        old=self.result()['summary']
        large=('a\n'*13000)+'MIDDLE-FACT'+('z'*8500)
        save(self.archive,[turn(0),turn(1,large),turn(2,role='support')])
        self.provider.calls.clear()
        self.assertTrue(self.process())
        first=self.provider.calls[0]
        self.assertEqual(self.result()['status'],'pending')
        self.assertEqual(self.result()['previous_summary'],old)
        self.provider.fail=True
        self.assertTrue(self.process())
        failed=self.provider.calls[-1]
        self.assertEqual(self.result()['previous_summary'],old)
        self.assertFalse(self.process())  # respects backoff
        self.provider.fail=False
        self.due()
        reopened=MailArchive(self.path,self.archive.mailbox)
        self.assertTrue(self.process(reopened))
        self.assertEqual(self.provider.calls[2],failed)
        self.drain(reopened)
        # The failed batch was not committed; only that exact batch is retried.
        completed=[first,*self.provider.calls[2:]]
        self.assertEqual(''.join(t['body'] for p in completed for t in p['turns'] if t['id']=='1'),large)
        self.assertEqual(sum(t['id']=='2' for p in completed for t in p['turns']),1)
        self.assertEqual(self.result(reopened)['summary']['status_summary'],'MIDDLE-FACT')

    def test_legacy_complete_reuse_and_partial_requires_new_source_or_explicit(self):
        original=[turn(0),turn(1,role='support'),turn(2)]
        save(self.archive,original)
        self.legacy(self.source())
        self.assertEqual(self.result()['status'],'ready')
        self.assertEqual(reading.schedule_thread(self.archive,self.source())['summary'],value('legacy'))
        self.assertFalse(self.process())
        save(self.archive,[*original,turn(3)])
        self.assertTrue(self.process())
        self.assertEqual(self.provider.calls[-1]['previous_summary'],value('legacy'))
        self.assertEqual([p['id'] for p in self.provider.calls[-1]['turns']],['3'])
        self.archive.remove('sample')
        original=[turn(i) for i in range(15)]
        save(self.archive,original)
        self.legacy(self.source())
        save(self.archive,original)
        self.archive.update_state(inbound_arrivals=[('sample','14')])
        self.assertEqual(self.result()['status'],'missing')
        self.assertEqual(self.result()['previous_summary'],value('legacy'))
        self.assertFalse(self.process())
        self.provider.calls.clear()
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        self.assertNotIn('previous_summary',self.provider.calls[0])
        self.assertEqual([p['id'] for ask in self.provider.calls for p in ask['turns']],
                         [str(i) for i in range(15)])

    def test_existing_ready_summary_with_late_attachment_is_repaired_once(self):
        save(self.archive,[turn(0)])
        original = self.source()
        self.archive.save_message_reading('sample',document_reading.ENGINE,dict(
            message_id='0',index=0,filename='evidence.txt',status='read',text='late document fact'))
        self.legacy(original)
        self.assertEqual(self.result()['previous_summary'],value('legacy'))
        self.assertEqual(self.result()['status'],'missing')
        self.provider.fail = True
        self.assertFalse(self.process())  # idle tick queues only one stale result
        self.assertTrue(self.process())
        self.assertEqual(self.result()['status'],'pending')
        self.assertEqual(self.result()['previous_summary'],value('legacy'))
        self.provider.fail = False
        self.due()
        self.assertTrue(self.process())
        self.assertEqual(self.provider.calls[-1]['turns'][0]['attachments'],['late document fact'])
        self.assertEqual(self.result()['status'],'ready')
        self.assertFalse(self.process(MailArchive(self.path,self.archive.mailbox)))
        self.assertEqual(len(self.provider.calls),2)

    def test_invalid_old_mirror_does_not_block_later_reconciliation(self):
        for name in ('broken','sample'):
            save(self.archive,[turn(0)],thread=name)
            with self.archive.connection() as db:
                db.execute("""INSERT INTO mail_chinese_reading
                    (mailbox,thread_id,message_id,mode,revision,status,result)
                    VALUES (?,?,?,?,?,'ready',?)""",
                    (self.archive.mailbox,name,reading.THREAD_MESSAGE_ID,reading.THREAD_MODE,
                     'older revision',json.dumps({'summary':value('prior')})))
        with self.archive.connection() as db:
            db.execute("UPDATE mail_threads SET snapshot=? WHERE mailbox=? AND id=?",
                       (b'invalid archive',self.archive.mailbox,'broken'))
        self.assertFalse(self.process())
        self.assertFalse(self.process())
        self.assertTrue(self.process())
        self.assertEqual(self.result()['status'],'ready')
        self.assertEqual(len(self.provider.calls),1)

    def test_legacy_repair_checks_only_existing_pending_threads_in_its_mailbox(self):
        save(self.archive,[turn(0)])
        self.legacy(self.source())
        save(self.archive,[turn(1)],thread='never-summarized')
        other = MailArchive(self.path,'other@example.test')
        save(other,[turn(0)])
        with other.connection() as db:
            db.execute("""INSERT INTO mail_chinese_reading
                (mailbox,thread_id,message_id,mode,revision,status,result)
                VALUES (?,?,?,?,?,'ready',?)""",
                (other.mailbox,'sample',reading.THREAD_MESSAGE_ID,reading.THREAD_MODE,
                 'old revision',json.dumps({'summary':value('other')})))
        self.assertFalse(self.process())
        self.assertFalse(self.process())
        self.assertEqual(self.provider.calls,[])
        self.assertEqual(self.result()['summary'],value('legacy'))
        self.assertEqual(self.result(other)['status'],'missing')
        self.assertEqual(reading.lookup_thread(self.archive,
            reading.archive_thread_source(self.archive,'never-summarized'))['status'],'missing')
        self.assertFalse(self.process(other))
        self.assertTrue(self.process(other))
        self.assertEqual(self.result(other)['status'],'ready')

    def test_edited_history_and_attachment_change_rebuild(self):
        original=[turn(i) for i in range(3)]
        save(self.archive,original)
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        self.provider.calls.clear()
        save(self.archive,[original[0],turn(1,'correcting an older message'),original[2]])
        self.assertTrue(self.process())
        self.assertNotIn('previous_summary',self.provider.calls[-1])
        self.assertEqual([p['id'] for p in self.provider.calls[-1]['turns']],['0','1','2'])
        self.archive.save_message_reading('sample',document_reading.ENGINE,dict(
            message_id='1',index=0,filename='evidence.txt',status='read',text='attachment fact'))
        self.assertTrue(self.process())
        self.assertNotIn('previous_summary',self.provider.calls[-1])
        self.assertEqual(self.provider.calls[-1]['turns'][1]['attachments'],['attachment fact'])
        self.archive.save_message_reading('sample',document_reading.ENGINE,dict(
            message_id='1',index=0,filename='evidence.txt',status='read',text='attachment fact'))
        self.assertFalse(self.process())

    def test_concurrent_new_mail_does_not_overwrite_last_good_result(self):
        original=[turn(0)]
        save(self.archive,original)
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        old=self.result()['summary']
        more=[*original,turn(1,'new client question')]
        save(self.archive,more)
        self.provider.interrupt=lambda:save(self.archive,[*more,turn(2,role='support')])
        self.assertFalse(self.process())
        self.assertEqual(self.result()['previous_summary'],old)
        self.assertEqual(self.result()['status'],'pending')
        self.assertTrue(self.process())
        self.assertEqual(self.provider.calls[-1]['previous_summary'],old)
        self.assertEqual([p['id'] for p in self.provider.calls[-1]['turns']],['1','2'])
        self.assertEqual(self.result()['status'],'ready')

    def test_failure_exhaustion_then_manual_retry_preserves_good_result(self):
        save(self.archive,[turn(0)])
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        old=self.result()['summary']
        save(self.archive,[turn(0),turn(1)])
        self.provider.fail=True
        for _ in range(3):
            self.due()
            self.assertTrue(self.process())
        self.assertEqual(self.result()['status'],'failed')
        self.assertEqual(self.result()['previous_summary'],old)
        self.assertFalse(self.process())
        self.archive.update_state(inbound_arrivals=[('sample','1')])
        self.assertEqual(self.result()['status'],'failed')
        self.provider.fail=False
        reading.schedule_thread(self.archive,self.source())
        self.assertTrue(self.process())
        self.assertEqual(self.provider.calls[-1]['previous_summary'],old)
        self.assertEqual(self.result()['status'],'ready')

    def test_isolation_and_archive_deletion(self):
        save(self.archive,[turn(0,'MIDDLE-FACT')])
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        second=MailArchive(self.path,'another@example.test')
        save(second,[turn(0)])
        self.assertEqual(self.result(second),{'status':'missing'})
        reading.schedule_thread(second,self.source(second))
        self.assertTrue(self.process(second))
        self.assertNotIn('previous_summary',self.provider.calls[-1])
        self.archive.remove('sample')
        with self.archive.connection() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM mail_thread_summary_checkpoint WHERE mailbox=?',
                                         (self.archive.mailbox,)).fetchone())
        self.assertEqual(self.result(second)['status'],'ready')

    def test_unmigrated_readonly_mirror(self):
        save(self.archive,[turn(0)])
        self.legacy(self.source())
        with self.archive.connection() as db:
            db.execute('DROP TABLE mail_thread_summary_checkpoint')
        readonly=MailArchive(self.path,self.archive.mailbox,read_only=True)
        self.assertEqual(self.result(readonly)['summary'],value('legacy'))
        with readonly.connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_thread_summary_checkpoint'").fetchone())

    def test_duplicate_conflict_missing_id_and_inconsistent_order_are_safe(self):
        original=[turn(0),turn(1)]
        save(self.archive,original)
        reading.schedule_thread(self.archive,self.source())
        self.drain()
        revision=self.source().revision
        save(self.archive,[original[0],original[1],dict(original[1])])
        self.assertEqual(self.source().revision,revision)
        self.assertFalse(self.process())
        save(self.archive,[*original,turn(1,'conflicting duplicate')])
        self.assertIsNone(self.source())
        self.assertFalse(self.process())
        save(self.archive,[*original,dict(turn(3),id='',received_ms=1001)])
        self.assertIsNone(self.source())
        self.assertFalse(self.process())
        save(self.archive,[turn(1),dict(turn(3),received_ms=0),turn(0)])
        self.assertIsNone(self.source())
        self.assertFalse(self.process())
        save(self.archive,original)
        self.assertEqual(self.result()['status'],'ready')
        self.assertFalse(self.process())

    def test_empty_body_with_actual_attachment_facts_is_eligible(self):
        blank=[turn(0,'')]
        save(self.archive,blank)
        self.assertIsNone(self.source())
        self.archive.save_message_reading('sample',document_reading.ENGINE,dict(
            message_id='0',index=0,filename='evidence.txt',status='read',text='attachment fact'))
        source=self.source()
        self.assertIsNotNone(source)
        self.assertEqual(source.turns[0]['attachments'],['attachment fact'])
        reading.schedule_thread(self.archive,source)
        self.assertTrue(self.process())
        self.assertEqual(self.provider.calls[-1]['turns'][0]['attachments'],['attachment fact'])
