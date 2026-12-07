import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock,patch

import test_workbench as wb
import test_api
from app import main, review_mail
from app.operations import OperationsStore
from app.workbench_features import FeatureStore


class Atomic(unittest.TestCase):
    def test_account_claim_race_fenced_expiry(self):
        with tempfile.TemporaryDirectory() as folder:
            dbs=[OperationsStore('sqlite',str(Path(folder)/'ops.sqlite')) for _ in range(6)]
            for db in dbs:self.addCleanup(db.close)
            args=('mail','d','rev','thread',True)
            tokens=[db.prepare_human_send(*args,str(i))['token'] for i,db in enumerate(dbs)]
            self.assertIsNone(dbs[0].claim_human_send('mail','d',tokens[0],'1'))
            with ThreadPoolExecutor(6) as pool:
                claims=list(pool.map(lambda i:dbs[i].claim_human_send('mail','d',tokens[i],str(i)),range(6)))
            self.assertEqual(sum(map(bool,claims)),1)
            token=next(r['token'] for r in claims if r)
            with patch('time.time',return_value=3000000000):
                new=dbs[1].prepare_human_send(*args,'again')
                self.assertFalse(dbs[2].dispatch_human_send('mail','d',token,'thread','x'))
                dbs[3].claim_human_send('mail','d',new['token'],'again')
                self.assertTrue(dbs[3].dispatch_human_send('mail','d',new['token'],'thread','x'))
            with patch('time.time',return_value=3000002000):
                self.assertEqual(dbs[4].human_send_status('mail','d')['state'],'unknown')
                self.assertFalse(dbs[5].prepare_human_send(*args,'x'))

    def test_dedup_key_and_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            s=FeatureStore(Path(folder)/'features.db','mail')
            args=['d','r','a','rewrite','auto']
            self.assertTrue(s.new_job(*args)[1])
            self.assertFalse(s.new_job(*args)[1])
            for i,other in enumerate(['d2','rev2','b','followup','en']):
                changed=args.copy()
                changed[i]=other
                self.assertTrue(s.new_job(*changed)[1])


class Boundary(unittest.TestCase):
    ready=wb.TestWorkbench.ready
    setUp=wb.TestWorkbench.setUp
    tearDown=wb.TestWorkbench.tearDown
    prepare=wb.TestWorkbench.prepare

    def confirm(self):
        token=self.prepare().json()['token']
        return self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json=dict(token=token,confirmed=True))

    def test_adapter_read_failure_and_unknown_transport(self):
        self.gmail.send_review_snapshot.side_effect=lambda *a:review_mail.send_snapshot(MagicMock(),*a)
        with patch.object(review_mail,'read_draft',side_effect=TimeoutError):
            self.assertEqual(self.confirm().headers['X-Send-State'],'blocked')
        self.gmail.send_review_snapshot.side_effect=TimeoutError()
        self.assertEqual(self.confirm().headers['X-Send-State'],'unknown')
        self.assertEqual(self.prepare().headers['X-Send-State'],'unknown')
        self.assertEqual(self.gmail.send_review_snapshot.call_count,2)

    def test_scan_writer_available_and_new_job_lease_held(self):
        async def work(job):
            db=main.get_mailbox_operations()
            self.assertTrue(db.acquire('mailbox-work','human',1))
            self.assertFalse(db.acquire('scan-worker','other',1))
            db.release('mailbox-work','human')
            return {}
        self.ops.enqueue('scan',{'dry_run':True})
        with patch.object(main,'execute_job',side_effect=work):
            self.assertTrue(asyncio.run(main.run_one_job()))
        self.assertEqual(self.ops.jobs()[0]['status'],'completed')

    def test_old_worker_cannot_write_after_job_ownership_changes(self):
        async def lost(job):
            self.assertTrue(self.ops.abandon(job['id'],job['owner']))
            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                await main.gmail_call('update_review_draft','r1',wb.REV,'stale')
            return {}
        self.ops.enqueue('scan',{'dry_run':False})
        with patch.object(main,'execute_job',side_effect=lost):
            asyncio.run(main.run_one_job())
        self.gmail.update_review_draft.assert_not_called()
