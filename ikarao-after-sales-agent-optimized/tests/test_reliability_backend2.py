import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import test_workbench as wb
import test_independent_no_reply as nr
import test_api
from app import feature_routes as fr, review_routes as rr


class Editing(unittest.TestCase):
    ready=wb.TestWorkbench.ready
    setUp=wb.TestWorkbench.setUp
    tearDown=wb.TestWorkbench.tearDown
    inbound=nr.IndependentNoReply.inbound
    decide=nr.IndependentNoReply.decide

    def put(self,ids):
        return self.client.put('/review/drafts/r1',headers=test_api.HEADERS,
            json=dict(revision=wb.REV,body='Synthetic content',upload_ids=ids))

    def test_saved_file_protected_while_program_is_writing(self):
        r=self.client.post('/review/drafts/r1/uploads?filename=fixture.txt',content=b'synthetic',headers=test_api.HEADERS)
        uid=r.json()['id']
        started,leave=threading.Event(),threading.Event()
        orig=self.gmail.update_review_draft.side_effect
        def slow(*args):
            started.set()
            self.assertTrue(leave.wait(5))
            return orig(*args)
        self.gmail.update_review_draft.side_effect=slow
        with ThreadPoolExecutor(2) as pool:
            saving=pool.submit(self.put,[uid])
            try:
                self.assertTrue(started.wait(3))
                deletion=self.client.delete('/review/uploads/'+uid,headers=test_api.HEADERS)
                self.assertEqual(deletion.status_code,409)
            finally:leave.set()
            self.assertEqual(saving.result().status_code,200)
        self.assertTrue(fr.store().file(uid)['attached'])
        self.assertTrue((fr.store().folder/uid).exists())

    def test_staging_and_presence_are_actor_scoped(self):
        self.inbound('m',1)
        uid=self.client.post('/review/drafts/r1/uploads?filename=test.txt',content=b'test',headers=test_api.HEADERS).json()['id']
        def inspect(actor):
            with patch.object(rr.UserStore,'session',return_value=dict(id=actor,role='staff',active=True,name=actor,username=actor)):
                rows=self.client.get('/review/drafts/r1/staged-uploads').json()['items']
                busy=self.client.put('/review/threads/t1/messages/m/presence',headers={'Origin':'http://testserver'},json={}).json()['busy']
                return [r['id'] for r in rows],busy
        self.assertEqual(inspect('operator'),([uid],False))
        self.assertEqual(inspect('other'),([],True))
        with patch('time.time',return_value=time.time()+100):
            self.assertEqual(inspect('other'),([],False))

    def test_no_reply_prevents_old_editor_and_undo_reopens(self):
        self.inbound('m',1)
        rev=self.decide('m','no_reply',0).json()['disposition']['revision']
        self.assertEqual(self.put([]).headers['X-Reply-State'],'no_reply')
        self.gmail.update_review_draft.assert_not_called()
        self.assertEqual(self.decide('m','undo',rev).status_code,200)
        self.assertEqual(self.put([]).status_code,200)
