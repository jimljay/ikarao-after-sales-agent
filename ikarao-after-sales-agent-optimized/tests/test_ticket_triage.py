"""Synthetic mirror → structured provider → normal score, with no mail transport."""
import asyncio
import json
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import ticket_triage as tt, ticket_triage_worker as worker
from app.mail_archive import MailArchive
from app.mail_priority import fields
from app.operations import OperationsStore
from test_inbox_priority_language_v3 import msg, BOX, START, HOUR

class Model:
    def __init__(self,reply):
        self.reply=reply
        self.inputs=[]
    async def generate_with_tools(self,**kw):
        assert kw['tools']==kw['attachments']==[]
        rows=json.loads(kw['user_prompt'])
        self.inputs.append(rows)
        return SimpleNamespace(raw_text=json.dumps(self.reply(rows)))

def returns(rows):
    return {k:{'value':v,'quote':rows[ix]['text'].split('\n')[0],'turn':ix}
            for k,v,ix in [('goal','decide_keep_or_return',len(rows)-1),
                           ('impact','return_decision_pending',len(rows)-1),
                           ('fact','ordered_vs_received',0)]}


async def cancel_twice_while_blocked(test, task):
    for _ in range(2):
        test.assertTrue(task.cancel())
        # Deliver each cancellation separately, including any wake-up via a child task.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        test.assertFalse(task.done())


async def assert_cancelled_write_locked(test, operation, owner, method):
    """Pause a real SQLite write until cancellation has reached the caller."""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    resume = threading.Event()
    events = []
    write = getattr(owner, method)

    @asynccontextmanager
    async def lock(tid):
        events.append(('locked', tid))
        try:
            yield
        finally:
            events.append('released')

    def blocked_write(*args, **kwargs):
        events.append('started')
        loop.call_soon_threadsafe(started.set)
        if not resume.wait(5):
            raise TimeoutError('write was never resumed')
        result = write(*args, **kwargs)
        events.append('finished')
        return result

    with patch('app.main.draft_create_lock', lock), patch.object(owner, method, blocked_write):
        task = asyncio.create_task(operation)
        try:
            await asyncio.wait_for(started.wait(), 5)
            await cancel_twice_while_blocked(test, task)
            test.assertEqual(events, [('locked', 't'), 'started'])
        finally:
            resume.set()
        with test.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        test.assertEqual(events, [('locked', 't'), 'started', 'finished', 'released'])


class LeaseCancellation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ops = OperationsStore('sqlite', ':memory:')
        self.addCleanup(self.ops.close)
        mailbox = patch('app.main.get_mailbox_operations', return_value=self.ops)
        mailbox.start()
        self.addCleanup(mailbox.stop)

    async def cancel_during(self, method, *, expect_release=True):
        from app import main

        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()
        original = getattr(self.ops, method)
        entered = []

        def blocked(*args):
            loop.call_soon_threadsafe(started.set)
            if not resume.wait(5):
                raise TimeoutError('lease operation was never resumed')
            return original(*args)

        async def use_lease():
            async with main.resource_lease(['draft'], wait_seconds=0):
                entered.append(True)

        with patch.object(self.ops, 'acquire', wraps=self.ops.acquire) as acquire, \
             patch.object(self.ops, 'release', wraps=self.ops.release) as release:
            getattr(self.ops, method).side_effect = blocked
            task = asyncio.create_task(use_lease())
            try:
                await asyncio.wait_for(started.wait(), 5)
                await cancel_twice_while_blocked(self, task)
            finally:
                resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            acquire.assert_called_once()
            owner = acquire.call_args.args[1]
            if expect_release:
                release.assert_called_once_with('draft', owner)
            else:
                release.assert_not_called()
        self.assertEqual(entered, [True] if method == 'release' else [])

    async def test_double_cancel_during_successful_acquire_releases_late_lease(self):
        await self.cancel_during('acquire')
        self.assertTrue(self.ops.acquire('draft', 'next'))

    async def test_double_cancel_during_busy_acquire_preserves_other_owner(self):
        self.assertTrue(self.ops.acquire('draft', 'other'))
        await self.cancel_during('acquire', expect_release=False)
        self.assertTrue(self.ops.renew_lease('draft', 'other', 180))

    async def test_double_cancel_during_finally_waits_for_release(self):
        await self.cancel_during('release')
        self.assertTrue(self.ops.acquire('draft', 'next'))

    async def test_cancel_during_heartbeat_shutdown_propagates_after_release(self):
        from app import main

        async def use_lease():
            async with main.resource_lease(['draft']):
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(use_lease(), 5)
        self.assertTrue(self.ops.acquire('draft', 'next'))


class TicketTriage(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=MailArchive(str(Path(tmp.name)/'archive.db'),BOX)
        self.settings=SimpleNamespace(llm_api_key='synthetic',llm_model='fixture')
        self.provider=Model(returns)
    def save(self,*turns,store=None,tid='t'):
        store=store or self.store
        view={'thread_id':tid,'subject':'Re: Order','turns':list(turns)}
        s={'latest_customer_message_id':turns[-1]['id'],'reply_state':'pending'}
        store.save(view,s,[])
    def summary(self):
        with self.store.connection() as db:
            return json.loads(db.execute('select summary from mail_threads where mailbox=? and id=?',(BOX,'t')).fetchone()[0])
    def run_worker(self):
        return asyncio.run(worker.process(self.store,self.settings,self.provider))

    def test_claim_skips_newer_rows_missing_message_id_or_input_hash(self):
        valid = msg('Which cable should I use?')
        self.save(valid)
        expected_hash = self.summary()['triage_input_hash']
        for hour, field in enumerate(('latest_customer_message_id', 'triage_input_hash'), 1):
            self.save(msg('Which cable should I use?', hour), tid=field)
            with self.store.connection() as db:
                db.execute('UPDATE mail_threads SET summary=json_remove(summary, ?) WHERE id=?',
                           ('$.' + field, field))

        tid, _, mark = worker.claim(self.store, 100)
        self.assertEqual(tid, 't')
        self.assertEqual(mark['mid'], valid['id'])
        self.assertEqual(mark['input_hash'], expected_hash)
        self.assertEqual(mark['status'], 'running')
        self.assertIsNone(worker.claim(self.store, 101))

    def test_ad_gate_exception_still_runs_triage_and_restores_background_context(self):
        from app import mailboxes, stability

        async def run_cycle():
            previous = stability.background.get()
            self.assertTrue(await worker.one())
            self.assertEqual(stability.background.get(), previous)

        with patch('app.main.get_settings', return_value=self.settings), \
                patch('app.mail_sync.store', return_value=self.store), \
                patch('app.mail_ad_gate.enabled', return_value=True), \
                patch('app.mail_ad_gate.next_pending', side_effect=ValueError('bad input')) as gate, \
                patch.object(worker, 'process', return_value=True) as process, \
                self.assertLogs(worker.logger, level='WARNING'):
            asyncio.run(run_cycle())
            gate.assert_awaited_once_with(self.store, self.settings, guard=mailboxes.recheck)
            process.assert_awaited_once_with(self.store, self.settings, guard=mailboxes.recheck, after_gate=True)

    def test_double_cancel_during_finish_holds_lock_until_triage_commits(self):
        self.save(msg('Which model did I receive?'))
        operation = worker.process(self.store, self.settings, self.provider)
        asyncio.run(assert_cancelled_write_locked(self, operation, worker, 'finish'))
        self.assertEqual(self.summary()['ticket_triage']['status'], 'ready')

    def test_amazon_order_changes_local_fingerprint_but_not_model_input(self):
        orders = ('112-1234567-1234567', '112-7654321-7654321')
        hashes = []
        for order in orders:
            turn = msg(f'Which model did I receive for order {order}?')
            rows = tt.source_rows({'turns': [turn], 'subject': turn['subject']})
            self.assertNotIn(order, rows[0]['text'])
            self.assertIn('[redacted]', rows[0]['text'])
            self.save(turn)
            hashes.append(self.summary()['triage_input_hash'])
            self.assertEqual(hashes[-1], tt.fingerprint(rows))
            self.assertTrue(self.run_worker())
            self.assertEqual(self.summary()['ticket_triage']['status'], 'ready')
            prompt = self.provider.inputs[-1]
            self.assertEqual(prompt[0]['text'], rows[0]['text'])
            self.assertNotIn('order_refs', prompt[0])
            self.assertNotIn(order, json.dumps(prompt))
        self.assertNotEqual(hashes[0], hashes[1])
        self.assertEqual(self.provider.inputs[0], self.provider.inputs[1])

    def test_cjk_adjacent_order_refs_distinguish_shipments_only_locally(self):
        for first, second in (('IKA12345', 'IKA54321'), ('112-1234567-1234567', '112-7654321-7654321')):
            with self.subTest(first=first, second=second):
                samples = []
                for order in (first, second):
                    turn = msg(f'订单{order}未收到')
                    turn['subject'] = 'Re: Order'
                    rows = tt.source_rows({'turns': [turn], 'subject': turn['subject']})
                    self.assertEqual(rows[0]['text'], '订单[redacted]未收到')
                    self.save(turn)
                    self.assertEqual(self.summary()['triage_input_hash'], tt.fingerprint(rows))
                    self.assertTrue(self.run_worker())
                    prompt = self.provider.inputs[-1]
                    self.assertEqual(prompt[0]['text'], rows[0]['text'])
                    self.assertNotIn('order_refs', prompt[0])
                    self.assertNotIn(order, json.dumps(prompt))
                    samples.append(rows)
                a, b = samples
                self.assertNotEqual(tt.fingerprint(a), tt.fingerprint(b))
                self.assertTrue(tt.distinct_shipments(a[0], b[0]))
                self.assertFalse(tt.distinct_shipments(a[0], a[0]))
                self.assertEqual(self.provider.inputs[-2], self.provider.inputs[-1])

    def test_semantic_decision_changes_rating_and_survives_repeat_sync(self):
        a=msg('I bought the larger model. The carton carries a different name.')
        b=msg('Which one did you receive?',.12,'support')
        c=msg('Votre réponse déterminera si je le garde ou si je vous le renvoie.',.25)
        self.save(a,b,c)
        self.assertEqual(fields(self.summary(),c['id'],START+HOUR)['business_priority'],2)
        def indirect(rows):
            evidence=returns(rows)
            evidence['goal']['value']='ask_information'
            return evidence
        self.provider=Model(indirect)
        self.assertTrue(self.run_worker())
        s=self.summary()
        self.assertEqual(s['ticket_triage']['evidence']['fact']['message_id'],a['id'])
        self.assertNotIn('carton', json.dumps(s['ticket_triage']))
        self.assertEqual(fields(s,c['id'],START+HOUR)['business_priority'],4)
        self.assertEqual(fields(s,c['id'],START+HOUR)['priority_reason'],'')
        from app.mail_archive import _listed_summary
        listed=_listed_summary(json.dumps(s),rating_at=(c['id'],START+HOUR))
        self.assertEqual(listed['business_priority'],4)
        self.assertNotIn('ticket_triage',listed)
        self.assertNotIn('triage_input_hash',listed)
        self.assertEqual(fields(s,c['id'],START+100*HOUR)['business_priority'],5)
        self.save(a,b,c)
        self.assertFalse(self.run_worker())
        self.assertEqual(self.summary()['ticket_triage']['kind'],'return_decision')
    def test_changed_message_and_mailbox_isolation(self):
        a=msg('Compare our models please.')
        self.save(a)
        tid,_,mark=worker.claim(self.store,0)
        b=msg('Thanks, everything is resolved.',2)
        self.save(a,b)
        self.assertFalse(worker.finish(self.store,tid,mark,{'kind':'return_decision'}))
        newstore=MailArchive(self.store.path,'second@example.test')
        self.save(a,store=newstore)
        self.assertEqual(fields(self.summary(),b['id'],START+100*HOUR)['business_priority'],1)
        self.assertTrue(worker.claim(newstore,0))
    def test_bad_evidence_is_bounded_and_preserves_score(self):
        m=msg('Which cable can I use?')
        self.save(m)
        self.provider=Model(lambda rows:{k:{'value':v,'turn':0,'quote':'No such words'} for k,v in
                                         [('goal','decide_keep_or_return'),('fact','ordered_vs_received'),('impact','return_decision_pending')]})
        for i in range(3):
            self.run_worker()
            with self.store.connection() as db:
                db.execute("update mail_threads set summary=json_set(summary,'$.ticket_triage.next',0)")
        self.assertFalse(self.run_worker())
        self.assertEqual(len(self.provider.inputs),3)
        self.assertEqual(self.summary()['ticket_triage']['status'],'exhausted')
        self.assertEqual(fields(self.summary(),m['id'],START)['business_priority'],2)
    def test_product_difference_needs_actual_item_and_pending_decision(self):
        for report,expected in [
                ('I opened the package. The label reads Base.', 'return_decision'),
                ('If the package says Base what would it mean?', ''),
                ('I want to compare the two models online.', '')]:
            rows=[{'role':'customer','turn':0,'text':report},
                  {'role':'customer','turn':1,'text':'I will decide whether to send it back after your answer.'}]
            raw=returns(rows)
            raw['goal']['value']='ask_information'
            raw['fact']['value']='product_difference'
            self.assertEqual(tt.classification(tt.verified(json.dumps(raw),rows)),expected)
    def test_general_return_information_is_not_a_pending_decision(self):
        for event,impact in [('ordered_vs_received','information_only'),('unknown','return_decision_pending')]:
            self.assertEqual(tt.classification({k:{'value':v} for k,v in
                [('goal','ask_information'),('fact',event),('impact',impact)]}),'')
    def test_quoted_text_and_unrelated_customer_excluded(self):
        a=msg('confidential first customer notes');a['sender']='another@example.test'
        b=msg('Which edition is suitable?\n\nOn Friday someone wrote:\n> confidential quoted notes',1)
        self.save(a,b)
        self.run_worker()
        encoded=json.dumps(self.provider.inputs)
        self.assertNotIn('confidential',encoded)
        self.assertNotIn('another@example',encoded)
    def test_duplicate_claim_and_manual_override(self):
        m=msg('Original customer request')
        self.save(m)
        _,_,mark=worker.claim(self.store,100)
        self.assertIsNone(worker.claim(self.store,110))
        _,_,later=worker.claim(self.store,250)
        self.assertFalse(worker.finish(self.store,'t',mark,{}))
        with self.store.connection() as db:
            db.execute("update mail_threads set summary=json_set(summary,'$.priority_override',json(?))",
                       (json.dumps({'priority':2,'message_id':m['id'],'reason':'人工核对'}),))
        self.assertTrue(worker.finish(self.store,'t',later,{**later,'status':'ready','kind':'return_decision'}))
        self.assertEqual(fields(self.summary(),m['id'],START+100*HOUR)['priority_reason'],'人工核对')
