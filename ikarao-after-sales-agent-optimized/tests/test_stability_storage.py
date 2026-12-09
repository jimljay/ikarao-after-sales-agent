"""No external accounts, network, or production directories."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock
import uuid

from app import storage_budget as budget, document_worker as worker, document_reading as docs
from app.review_attachments import read_attachment
from app.workbench_features import FeatureStore


class Storage(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.folder=self.root/'cache'
        env=patch.dict(os.environ,MAIL_ATTACHMENT_CACHE_DIR=str(self.folder),MAIL_ATTACHMENT_CACHE_MAX_BYTES='1024')
        env.start()
        self.addCleanup(env.stop)
        self.client=MagicMock(support_email='fake@example.invalid')
        self.api=self.client.service.users.return_value.messages.return_value
        self.api.get.return_value.execute.return_value={'threadId':'t','payload':{'filename':'data.txt','body':{'data':'aGk='}}}

    def disk(self,used,free):
        return patch.object(budget.shutil,'disk_usage',return_value=SimpleNamespace(used=used*1024**2,free=free*1024**2,total=(used+free)*1024**2))

    def test_thresholds_and_reserve(self):
        for used,free,expected in [(69_000,31_000,'normal'),(70_000,30_000,'warning'),(80_000,20_000,'high'),
                                    (90_000,10_000,'critical'),(500,2048,'high'),(200,512,'critical')]:
            with self.disk(used,free):
                state=budget.disk_state(self.root)
                self.assertEqual(state['level'],expected)
                self.assertEqual(state['upload_allowed'],expected!='critical')
        with self.disk(200,513):
            self.assertFalse(budget.disk_state(self.root,2*1024**2)['upload_allowed'])

    def test_cache_miss_and_failure_do_not_lose_read(self):
        with self.disk(100,100):
            self.assertEqual(read_attachment(self.client,'t','m',0)['data'],b'hi')
            self.assertFalse(list(self.folder.glob('*.bin')))
        with patch.object(budget.tempfile,'NamedTemporaryFile',side_effect=OSError(28,'ENOSPC')):
            self.assertEqual(read_attachment(self.client,'t','m',0)['data'],b'hi')
        for _ in range(2):self.assertEqual(read_attachment(self.client,'t','m',0)['data'],b'hi')
        self.assertEqual(self.api.get.call_count,3)

    def test_global_quota_ttl_and_foreign_files(self):
        self.folder.mkdir()
        safe=self.folder/'keep.db'
        safe.write_bytes(b'private')
        link=self.folder/('f'*64+'.bin')
        link.symlink_to(safe)
        def write(i):
            budget.save(self.folder/('%064x'%i),b'a'*300,{'filename':'a','mime_type':'text/plain'})
        with ThreadPoolExecutor(5) as pool:list(pool.map(write,range(15)))
        self.assertLessEqual(budget.sweep_cache()['bytes'],1024)
        self.assertEqual(len(list(self.folder.glob('*.json'))),2)
        with patch.dict(os.environ,MAIL_ATTACHMENT_CACHE_TTL_HOURS='0'):
            self.assertEqual(budget.sweep_cache()['removed'],2)
        self.assertTrue(link.is_symlink())
        self.assertEqual(safe.read_bytes(),b'private')

    def add(self,age=49,attached=0,active=0):
        f=uuid.uuid4().hex
        with self.store.db() as db:
            db.execute('INSERT INTO uploads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (f,self.store.mailbox,'d','actor','sample.pdf','application/pdf',3,f,time.time()-age*3600,attached,active,time.time()+60))
        (self.store.folder/f).write_bytes(b'pdf')
        return f

    def test_48h_protect_preview_sent_attachments_and_concurrent_save(self):
        self.store=FeatureStore(self.root/'f.db','box')
        old=self.add()
        protected=[self.add(47),self.add(active=1),self.add(attached=1),self.add(),self.add()]
        self.store.put_preview(uuid.uuid4().hex,'d','actor',{'raw':'fake','view':{}},[protected[3]],time.time()+60)
        stale=self.store.stale_uploads()
        self.store.attach('d',[protected[2],protected[4]])
        for row in stale:self.store.expire_upload(row)
        self.assertIsNone(self.store.file(old))
        for f in protected:
            self.assertIsNotNone(self.store.file(f))
            self.assertTrue((self.store.folder/f).exists())

    def test_receipt_scopes_rejection_to_current_attempt(self):
        self.store=FeatureStore(self.root/'f.db','a')
        prior=self.add(active=1)
        new=self.add()
        self.store.track('d')
        ids=[prior,new]
        first=self.store.activate_selection('d',ids,True)
        other=FeatureStore(self.root/'f.db','b')
        self.assertEqual(other.deactivate_selection('d',ids,True,first),0)
        self.assertEqual(self.store.deactivate_selection('d',ids,True,first),2)
        self.assertIsNotNone(self.store.public_file(prior))
        self.assertIsNone(self.store.public_file(new))
        self.assertFalse(self.store.track('d')['active'])
        self.store.activate_selection('d',ids,True)
        self.assertEqual(self.store.deactivate_selection('d',ids,True,first),0)
        self.assertIsNotNone(self.store.public_file(new))
        self.assertTrue(self.store.track('d')['active'])

    def test_worker_refuses_excess_then_recovers(self):
        with patch.object(worker,'SLOTS',__import__('threading').BoundedSemaphore(1)):
            with worker.slot():
                with self.assertRaises(docs.WorkerBusy):docs.read_document(b'ab','a.txt','text/plain')
            self.assertEqual(docs.read_document(b'ab','a.txt','text/plain')['text'],'ab')

    @unittest.skipUnless(os.name=='posix','process groups require POSIX')
    def test_hard_timeout_kills_descendant(self):
        child="import time,pathlib;time.sleep(.9);pathlib.Path('escaped').touch()"
        parent=f"import subprocess,sys,time,pathlib;subprocess.Popen([sys.executable,'-c',{child!r}]);pathlib.Path('started').touch();time.sleep(15)"
        with self.assertRaises(TimeoutError):
            worker.run([sys.executable,'-c',parent],b'',.5,{},self.root)
        self.assertTrue((self.root/'started').exists())
        time.sleep(.95)
        self.assertFalse((self.root/'escaped').exists())

    def test_native_process_environment_and_malformed_preview(self):
        with patch.dict(os.environ,FAKE_PRIVATE_TOKEN='never-copy'),patch.object(worker,'run',wraps=worker.run) as run:
            with self.assertRaises(docs.DocumentError):docs.preview(b'bad','x.pdf','application/pdf')
            self.assertNotIn('FAKE_PRIVATE_TOKEN',run.call_args.args[3])


class UploadLifecycle(unittest.TestCase):
    import test_workbench as _workbench
    import test_api as _api
    ready=_api.TestAPI.ready
    setUp=_workbench.TestWorkbench.setUp
    tearDown=_workbench.TestWorkbench.tearDown

    def upload(self):
        return self.client.post('/review/drafts/r1/uploads?filename=sample.pdf',
                                headers=self._api.HEADERS,content=b'synthetic')

    def test_quota_and_critical_water_do_not_leave_partial_files(self):
        from app import feature_routes as routes
        store=routes.store()
        prior=set(store.folder.iterdir())
        with patch.dict(os.environ,MAIL_UPLOAD_MAX_BYTES='1'):
            self.assertEqual(self.upload().status_code,507)
        with patch.object(routes,'disk_state',return_value={'upload_allowed':False}):
            self.assertEqual(self.upload().status_code,507)
        self.assertEqual(prior,set(store.folder.iterdir()))
        self.assertFalse(store.upload_rows('r1'))
        self.gmail.send_review_draft.assert_not_called()

    def test_sweep_rechecks_draft_lock_no_gmail(self):
        from app import feature_routes as routes
        s=routes.store()
        file=self.upload().json()['id']
        with s.db() as db:db.execute('UPDATE uploads SET created=? WHERE id=?',(time.time()-49*3600,file))
        self.gmail.read_review_draft=MagicMock(side_effect=AssertionError("no mailbox calls"))
        self.assertEqual(asyncio.run(routes.sweep_staged(s)),1)
        self.assertIsNone(s.file(file))
        self.assertFalse((s.folder/file).exists())
        self.gmail.read_review_draft.assert_not_called()
