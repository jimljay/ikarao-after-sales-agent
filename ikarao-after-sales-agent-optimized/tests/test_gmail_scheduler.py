"""Deterministic budgets and bounded scheduling, without a Gmail transport."""
import threading
import time
import unittest
from unittest.mock import patch
from app import gmail_scheduler as gs


class Clock:
    def __init__(self):
        self.now = 0.
    def read(self):
        return self.now
    def wait(self, seconds):
        self.now += seconds


class Admission(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.s = gs.Scheduler(self.clock.read,self.clock.wait)
        self.keys = {'project':'p', 'user':'a'}
        self.config = patch.dict('os.environ',{'GMAIL_PROJECT_BURST_UNITS':'10','GMAIL_PROJECT_UNITS_PER_SEC':'5',
                                               'GMAIL_MAILBOX_BURST_UNITS':'10','GMAIL_MAILBOX_UNITS_PER_SEC':'10'})
        self.config.start()
        self.addCleanup(self.config.stop)

    def test_project_and_user_budget_and_oversize_request(self):
        for user in ('a','b'):
            with self.s.admit({**self.keys,'user':user},['gmail.users.threads.get']):pass
        self.assertEqual(self.clock.now,2)
        with self.s.admit(self.keys,['gmail.users.drafts.send']):pass
        with self.s.admit(self.keys,['gmail.users.getProfile']):pass
        self.assertGreaterEqual(self.clock.now,22)
        self.assertIn('b',self.s.buckets)

    def test_deadline_removes_waiter_and_releases_lane(self):
        with self.s.admit(self.keys,['gmail.users.threads.get']):pass
        token=gs.deadline.set(0.1)
        try:
            with self.assertRaises(gs.WindowEnded),self.s.admit(self.keys,['gmail.users.threads.get']):pass
        finally:gs.deadline.reset(token)
        self.assertEqual(self.s.queue,[])
        with self.s.admit(self.keys,['gmail.users.threads.get']):pass

    def test_priority_and_aged_background(self):
        age=gs.Ticket('p','a','document',0)
        now=1.
        staff=gs.Ticket('p','a','interactive',now)
        self.assertLess(self.s.rank(staff,now),self.s.rank(age,now))
        self.assertLess(self.s.rank(age,9.),self.s.rank(gs.Ticket('p','a','interactive',9.),9.))

    def test_competing_waiters_admit_staff_first_and_an_aged_document_first(self):
        for arrival, expected in [(1, 'interactive'), (9, 'document')]:
            with self.subTest(arrival=arrival):
                clock = Clock()
                scheduler = gs.Scheduler(clock.read)
                both_waiting = threading.Event()
                document_waiting = threading.Event()
                admitted = []

                def wait(seconds):
                    document_waiting.set()
                    if len(scheduler.queue) == 2:
                        both_waiting.set()
                    scheduler.condition.wait(seconds)

                scheduler.wait = wait
                # Freeze the project budget until both callers are in the queue.
                scheduler.buckets['p'] = gs.Bucket(-1000, 0)

                def request(priority):
                    gs.lane.set(priority)
                    with scheduler.admit(self.keys, ['gmail.users.getProfile']):
                        admitted.append(priority)

                workers = [threading.Thread(target=request, args=(lane,), daemon=True)
                           for lane in ('document', 'interactive')]
                workers[0].start()
                self.assertTrue(document_waiting.wait(2))
                with scheduler.condition:
                    clock.now = arrival
                workers[1].start()
                self.assertTrue(both_waiting.wait(2))
                with scheduler.condition:
                    scheduler.buckets['p'].tokens = 10
                    scheduler.condition.notify_all()
                for worker in workers:
                    worker.join(2)
                self.assertEqual(len(admitted), 2)
                self.assertEqual(admitted[0], expected)

    def test_discovery_transports_are_owned_by_one_worker_and_lane(self):
        from app.gmail_client import GmailServiceClient
        from unittest.mock import patch
        with patch('googleapiclient.discovery.build', side_effect=lambda *a, **kw: kw['http']):
            root = GmailServiceClient('test-client', '', '', 'synthetic')
            current = root.worker_client('mirror')
            self.assertIs(current, root.worker_client('mirror'))
            self.assertIsNot(current.service, root.worker_client('interactive').service)
            other = []
            thread = threading.Thread(target=lambda: other.append(root.worker_client('mirror')))
            thread.start()
            thread.join(2)
            self.assertIsNot(current.service.http, other[0].service.http)

    def test_background_concurrency_shared_across_lanes(self):
        s=gs.Scheduler()
        entered=threading.Event()
        def document():
            gs.lane.set('document')
            with s.admit(self.keys,['gmail.users.getProfile']):entered.set()
        t=gs.lane.set('mirror')
        try:
            with s.admit(self.keys,['gmail.users.getProfile']):
                worker=threading.Thread(target=document)
                worker.start()
                self.assertFalse(entered.wait(0.03))
            worker.join(1)
            self.assertTrue(entered.is_set())
        finally:gs.lane.reset(t)

class Batches(unittest.TestCase):
    def test_list_routes_charge_each_subrequest_and_stop_at_refusal(self):
        from types import SimpleNamespace
        from contextlib import contextmanager
        from unittest.mock import MagicMock
        from app import review_mail,mailbox_workflow,gmail_quota
        from test_gmail_quota import refusal
        for name in ('drafts','search','list'):
            client=MagicMock()
            users=client.service.users()
            items=[{'id':str(n),'message':{'id':str(n)}} for n in range(8)]
            users.drafts().list().execute.return_value={'drafts':items}
            users.threads().list().execute.return_value={'threads':items}
            users.labels().list().execute.return_value={'labels':[]}
            resource='messages' if name=='drafts' else 'threads'
            method='gmail.users.'+resource+'.get'
            getattr(users,resource)().get.return_value=SimpleNamespace(methodId=method)
            charges=[]
            @contextmanager
            def charge(methods,**kwargs):
                charges.append(list(methods))
                yield
            def batch(callback):
                ids=[]
                def execute():
                    for mid in ids:callback(mid,None,refusal('userRateLimitExceeded'))
                return SimpleNamespace(add=lambda req,request_id:ids.append(request_id),execute=execute)
            client.service.new_batch_http_request.side_effect=batch
            with patch.object(gs,'dispatch',charge),patch('app.gmail_quota.record') as refused,patch('app.gmail_batch.count_response') as count:
                with self.assertRaises(Exception) as err:
                    if name=='drafts':review_mail.list_drafts(client)
                    elif name=='search':review_mail.search_threads(client)
                    else:mailbox_workflow.list_threads(client,'pending')
                self.assertEqual(gmail_quota.scope(err.exception),'user')
                self.assertEqual(charges,[[method,method]])
                self.assertEqual(refused.call_count,2)
                self.assertEqual(count.call_count,2)
                count.assert_called_with(method,403)

    def test_default_two_and_clamped_maximum_five(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from contextlib import nullcontext
        import os
        from app.gmail_batch import read_many
        for configured, expected in [(None,[2,2,2,2,2,2]),('99',[5,5,2])]:
            sizes=[]
            def batch(callback):
                ids=[]
                return SimpleNamespace(add=lambda request,request_id:ids.append(request_id),
                                       execute=lambda:sizes.append(len(ids)))
            client=MagicMock()
            client.service.new_batch_http_request.side_effect=batch
            with patch.dict(os.environ),patch.object(gs,'dispatch',return_value=nullcontext()),patch('app.gmail_quota.gate_status',return_value={'probe':False}):
                if configured is None:os.environ.pop('MAIL_SYNC_BATCH_SIZE',None)
                else:os.environ['MAIL_SYNC_BATCH_SIZE']=configured
                read_many(client,[{'id':str(i)} for i in range(12)],lambda i:i,lambda *args:None)
            self.assertEqual(sizes,expected)
