"""Only synthetic mail, local SQLite and injected transports."""
import asyncio
import base64
import json
import os
import sqlite3
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch
from googleapiclient.errors import HttpError
from httplib2 import Response
import test_workbench_dec08 as wb
import test_mailboxes_backend as mbtest
from app import main, mail_sync, mailboxes, stability, review_routes
from app.stability_scope import scope_context


def error(code=400,reason="INVALID_ARGUMENT"):
    return HttpError(Response({'status':code}),json.dumps({'error':{'code':code,'status':reason}}).encode())


def raw(tid,text,who='qa@example.test'):
    return {'id':tid,'historyId':'111','messages':[{'id':'m'+tid,'threadId':tid,'labelIds':['INBOX'],
            'internalDate':'1800000000000','payload':{'mimeType':'text/html','body':{
            'data':base64.urlsafe_b64encode(text.encode()).decode()},'headers':[{'name':'From','value':who},
            {'name':'Message-ID','value':'<'+tid+'@example.test>'},{'name':'Subject','value':'Question'}]}}]}


class Batch:
    def __init__(self,callback):self.cb=callback;self.q=[]
    def add(self,req,request_id):self.q.append((request_id,req))
    def execute(self):
        for tid,obj in self.q:self.cb(tid,obj,None)


class Backend(unittest.TestCase):
    ready=wb.NewMail.ready
    setUp=wb.NewMail.setUp
    tearDown=wb.NewMail.tearDown
    signature=wb.NewMail.signature
    create=wb.NewMail.create
    fields=wb.NewMail.fields

    def mirror(self):
        os.environ['MAIL_ARCHIVE_MIN_FREE_BYTES']='0'
        users=self.gmail.service.users()
        users.getProfile().execute.return_value={'emailAddress':self.gmail.support_email,'historyId':'111'}
        users.history().list.return_value.execute.return_value={'history':[{'messages':[
            {'threadId':'a'},{'threadId':'z'}]}],'historyId':'111'}
        rows={'a':raw('a','Unreadable'),'z':raw('z','Please help.')}
        users.threads().get.side_effect=lambda **kw:rows[kw['id']]
        self.gmail.service.new_batch_http_request.side_effect=Batch
        archive=mail_sync.store()
        archive.update_state(phase='incremental',history_id='100',token='',next_sync=0)
        return archive,users

    def tick(self):
        asyncio.run(mail_sync.tick(force=True))

    def test_single_record_three_retries_restart_and_recovery(self):
        a,users=self.mirror()
        original=mail_sync.parse_raw
        def parse(client,row):
            if row['id']=='a':raise ValueError('synthetic decoder')
            return original(client,row)
        with patch.object(mail_sync,'parse_raw',side_effect=parse):
            self.tick()
            self.assertIsNotNone(a.get('z'))
            self.assertEqual(a.state()['history_id'],'111')
            self.assertEqual(mail_sync.store().failures()[0]['attempts'],0)
            users.history().list.return_value.execute.return_value={'historyId':'112'}
            users.threads().get.side_effect=None
            users.threads().get.return_value.execute.return_value=raw('a','fixed')
            for i in range(3):
                with a.connection() as db:db.execute('UPDATE mail_repair SET next_retry=0')
                self.tick()
                self.assertEqual(a.failures()[0]['attempts'],i+1)
            self.assertEqual(a.failures()[0]['status'],'failed')
            self.assertEqual(a.failures(True),[])
        mail_sync.save_raw(self.gmail,raw('a','fixed'),isolate=True)
        self.assertEqual(a.failures(),[])
        self.assertIsNotNone(a.get('a'))

    def test_compensation_database_and_transport_errors_never_advance(self):
        a,u=self.mirror()
        with patch.object(mail_sync,'parse_raw',side_effect=ValueError()),patch.object(
                mail_sync.MailArchive,'repair',side_effect=sqlite3.OperationalError()):
            self.tick()
        self.assertEqual(a.state()['history_id'],'100')
        u.history().list.return_value.execute.side_effect=TimeoutError()
        self.tick()
        self.assertEqual(a.state()['history_id'],'100')
        self.assertEqual(a.failures(),[])

    def test_expired_pagination_is_stage_specific(self):
        a,u=self.mirror()
        a.update_state(token='expired')
        self.gmail.archive_history_changes=MagicMock(side_effect=error(400,'invalidPageToken'))
        self.tick()
        self.assertEqual((a.state()['token'],a.state()['history_id']),('','100'))
        self.gmail.archive_history_changes=MagicMock(return_value=dict(history_id='112',token=''))
        self.gmail.archive_sync_page=MagicMock(side_effect=error(404))
        os.environ['MAIL_ARCHIVE_OLDER']='true'
        a.update_state(older_token='expired')
        self.tick()
        self.gmail.archive_history_changes.assert_not_called()
        with patch('time.time',return_value=a.state()['next_sync']+1):
            self.tick()
            self.assertEqual((a.state()['phase'],a.state()['history_id'],a.state()['older_token']),('incremental','112',''))
            self.tick()
            self.gmail.archive_sync_page.assert_called_once()
        self.assertTrue(a.state()['older_error'])

    def test_stale_owner_cannot_commit(self):
        a,u=self.mirror()
        def takeover(*args):
            self.ops._atomic('lease:mail-archive-sync',lambda r:({**r,'until':0},True))
            self.assertTrue(self.ops.acquire('mail-archive-sync','next',120))
            marker=mail_sync.fence.set(None)
            try:a.update_state(history_id='300')
            finally:mail_sync.fence.reset(marker)
            return dict(history_id='200',token='')
        self.gmail.archive_history_changes=takeover
        self.tick()
        self.assertEqual(a.state()['history_id'],'300')
        self.assertEqual(self.ops.get('lease:mail-archive-sync')['owner'],'next')

    def test_mirror_does_not_block_interactive_transport(self):
        async def scenario():
            entered=threading.Event(); release=threading.Event()
            def slow():entered.set();release.wait(3)
            self.gmail.archive_history_changes=slow
            job=asyncio.create_task(main.gmail_call('archive_history_changes'))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,2))
                await asyncio.wait_for(main.gmail_call('get_profile'),.5)
                self.assertFalse(job.done())
            finally:
                release.set()
                await job
        asyncio.run(scenario())

    def test_readiness_detects_locked_history_but_health_and_directory_stay_available(self):
        main._settings=replace(main._settings,worker_enabled=False)
        stability.warm()
        self.assertEqual(self.client.get('/ready').status_code,200)
        with review_routes.archive().connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.client.get('/ready').status_code,503)
            self.assertEqual(self.client.get('/healthz').status_code,200)
            self.assertEqual(self.client.get('/review/mailboxes',headers=wb.H).status_code,200)
        self.assertEqual(self.client.get('/ready').status_code,200)

    def test_two_senders_provider_input_and_output(self):
        from app.agent_runner import AfterSalesAgentRunner
        from app.llm_providers import LLMGenerationResult
        a=raw('a','Private ALPHA_TEST_777. Order IKA123456.','first@example.test')
        b=raw('b','Can you explain how to pair the microphone?','second@example.test')
        a['messages']+=b['messages']
        a['id']='shared'
        for m in a['messages']:m['threadId']='shared'
        self.gmail.service.users().threads().get.return_value.execute.return_value=a
        c=self.gmail.fetch_thread_context('shared')
        self.assertFalse(c['order_id_hints'])
        self.assertEqual(len(c['turns']),1)
        c.update(attachment_readings=[{'message_id':'ma','text':'Private','status':'read'}],
                 attachments=[{'message_id':'ma'}],attachment_text='Private')
        self.assertFalse(scope_context(c,self.gmail.support_email)['attachments'])
        p=MagicMock();p.provider_name='fake'
        p.generate_with_tools=AsyncMock(return_value=LLMGenerationResult(json.dumps({
            'status_label':'AI-Draft-Ready','draft_reply':'Please confirm the microphone model. Your reference is ALPHA_TEST_777.'}),
            'fake','fake',[],[]))
        runner=AfterSalesAgentRunner(replace(self.settings,lingxing_mcp_url=''),provider=p)
        result=asyncio.run(runner.process_ticket({**c,'reply_language':'en'}))
        self.assertTrue(p.generate_with_tools.called)
        for call in p.generate_with_tools.call_args_list:
            self.assertNotIn('ALPHA_TEST_777',call.kwargs['user_prompt'])
            self.assertNotIn('first@example.test',call.kwargs['user_prompt'])
        self.assertEqual(result['draft_reply'],'')
        self.assertTrue(result['processing_error'])

    def post(self,path,**kw):
        return self.client.post(wb.DRAFT+path,headers=wb.H,**kw)

    def send_error(self,err):
        from app.feature_routes import store
        d=self.create()
        uid=self.post('/uploads?filename=proof.zip',content=b'PK sample').json()['id']
        path='/review/public/files/'+store().file(uid)['token']
        def prepare():return self.post('/prepare-send',json=self.fields(d,upload_ids=[uid]))
        approval=prepare()
        self.assertEqual(approval.status_code,200,approval.text)
        self.transport.send.return_value.execute.side_effect=err
        self.gmail.check_sent_marker=MagicMock(return_value=None)
        sent=self.post('/send',json={'confirmed':True,'token':approval.json()['token']})
        self.assertEqual(self.transport.send.return_value.execute.call_count,1)
        return sent.headers.get('X-Send-State'),self.client.get(path).status_code,prepare().status_code

    def test_rejected_can_preview_again_and_file_is_inactive(self):
        self.assertEqual(self.send_error(error()),('blocked',404,200))

    def test_rejected_send_persists_blocked_before_rollback_failure(self):
        from app.workbench_features import FeatureStore
        mailbox = self.settings.support_email
        states_at_rollback = []

        def fail_rollback(draft_id, *_):
            states_at_rollback.append(self.ops.human_send_status(mailbox, draft_id)['state'])
            raise RuntimeError('synthetic rollback failure')

        with patch.object(FeatureStore, 'deactivate_selection', side_effect=fail_rollback):
            state, _, retry_status = self.send_error(error())
        self.assertEqual(states_at_rollback, ['blocked'])
        self.assertEqual((state, retry_status), ('blocked', 200))

    def test_rejected_send_revokes_links_and_pixel_when_status_write_fails(self):
        from app.feature_routes import store
        draft = self.create()
        uploaded = self.post('/uploads?filename=proof.zip', content=b'PK sample')
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        upload_id = uploaded.json()['id']
        features = store()
        path = '/review/public/files/' + features.file(upload_id)['token']
        approval = self.post('/prepare-send', json=self.fields(draft, upload_ids=[upload_id], tracking=True))
        self.assertEqual(approval.status_code, 200, approval.text)
        token = approval.json()['token']
        self.transport.send.return_value.execute.side_effect = error()

        def fail_finish(*_):
            self.assertTrue(features.file(upload_id)['active'])
            self.assertTrue(features.tracking_status(draft['id'])['active'])
            raise sqlite3.OperationalError('database is locked')

        with patch.object(self.ops, 'finish_human_send', side_effect=fail_finish) as finish:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'database is locked'):
                self.post('/send', json={'confirmed': True, 'token': token})
        finish.assert_called_once_with(self.settings.support_email, draft['id'], token, 'blocked')
        self.transport.send.return_value.execute.assert_called_once()
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertFalse(features.tracking_status(draft['id'])['active'])

    def test_upload_keeps_committed_file_when_lock_release_fails(self):
        from app.feature_routes import store
        draft = self.create()
        lock = MagicMock()
        lock.__aexit__.side_effect = RuntimeError('synthetic lock release failure')
        content = b'attachment contents'

        with patch.object(main, 'draft_create_lock', return_value=lock):
            with self.assertRaisesRegex(RuntimeError, 'synthetic lock release failure'):
                self.post('/uploads?filename=proof.txt', content=content)

        lock.__aexit__.assert_awaited_once_with(None, None, None)
        features = store()
        rows = features.upload_rows(draft['id'])
        self.assertEqual(len(rows), 1)
        self.assertEqual((features.folder / rows[0]['id']).read_bytes(), content)

    def test_upload_added_after_preview_blocks_send(self):
        from app.feature_routes import store
        draft = self.create()
        uploaded = self.post('/uploads?filename=proof.zip', content=b'PK sample')
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        upload_id = uploaded.json()['id']
        saved = self.client.put(wb.DRAFT, headers=wb.H, json=self.fields(draft, upload_ids=[upload_id]))
        self.assertEqual(saved.status_code, 200, saved.text)
        approval = self.post('/prepare-send', json=self.fields(saved.json(), upload_ids=None))
        self.assertEqual(approval.status_code, 200, approval.text)
        token = approval.json()['token']
        features = store()
        preview = features.preview(token, draft['id'], features.file(upload_id)['actor'])
        self.assertEqual(preview['upload_ids'], [upload_id])

        added = self.post('/uploads?filename=extra.zip', content=b'PK extra')
        self.assertEqual(added.status_code, 200, added.text)
        sent = self.post('/send', json={'confirmed': True, 'token': token})
        self.assertEqual(sent.status_code, 409, sent.text)
        self.assertIn('请重新预览', sent.json()['detail'])
        self.transport.send.assert_not_called()

    def test_unknown_never_retries_and_matched_receipt_persists(self):
        self.assertEqual(self.send_error(TimeoutError()),('unknown',200,409))
        self.gmail.check_sent_marker.return_value={'message_id':'confirmed','thread_id':'th1'}
        for _ in range(2):
            status=self.client.get(wb.DRAFT+'/send-status',headers=wb.H).json()
            self.assertEqual(status['state'],'sent')
            self.gmail.check_sent_marker.return_value=None
        self.assertEqual(self.transport.send.return_value.execute.call_count,1)

    def test_multiple_addresses_single_field_allowed_duplicate_field_requires_correction(self):
        d=self.create()
        self.assertIn('b@example.test',d['cc'])
        m=self.raw['message']
        m['raw']=base64.urlsafe_b64encode(b'Cc: other@example.test\r\n'+base64.urlsafe_b64decode(m['raw'])).decode()
        self.assertEqual(self.client.get(wb.DRAFT,headers=wb.H).status_code,409)
        self.transport.send.assert_not_called()


    def test_background_lifespan_and_worker_exit(self):
        async def scenario():
            with patch.object(main,'worker_loop',new=AsyncMock(return_value=None)):
                async with main.lifespan(main.app):
                    await asyncio.sleep(.05)
                    result=await stability.readiness()
                    self.assertFalse(result['checks']['worker'])
                    self.assertEqual(result['status'],'not_ready')
        asyncio.run(scenario())

    def test_readiness_is_bounded_and_stale_sync_queue_disk_fail_closed(self):
        stability.warm()
        vals={name:MagicMock(done=lambda:False) for name in ['worker','scheduler','sync','profiles','maintenance']}
        with patch.dict(stability._tasks,vals,clear=True),patch.dict(stability._pulse,{k:time.monotonic() for k in vals},clear=True),patch.object(stability,'_started',time.monotonic()-300):
            os.environ['MAIL_SYNC_ENABLED']='true'
            mail_sync.store().update_state(last_success=time.time())
            self.assertEqual(asyncio.run(stability.readiness())['status'],'ready')
            mail_sync.store().update_state(last_success=time.time()-2000)
            job,_=self.ops.enqueue('scan',{'dry_run':True})
            self.ops._atomic('job:'+job['id'],lambda row:({**row,'available_at':time.time()-2000},True))
            with patch('app.storage_budget.disk_state',return_value=dict(level='critical',free_bytes=1,reserve_bytes=5)):
                check=asyncio.run(stability.readiness())['checks']
            for name in ('sync','queue','disk'):self.assertFalse(check[name])
        with patch('app.stability.checks',side_effect=sqlite3.DatabaseError()):
            self.assertEqual(self.client.get('/ready').status_code,503)

    def test_priority_and_two_scopes_for_followup(self):
        self.ops.enqueue('scan',{'dry_run':True})
        self.ops.enqueue('workbench_prepare',{'thread_id':'t1'})
        self.assertEqual(self.ops.claim('owner',3)['type'],'workbench_prepare')
        view={'turns':[{'id':'a','sender':'a@example.test','body':'order IKA123456'},
                       {'id':'b','sender':'b@example.test','body':'How to pair?\n> order IKA123456','quoted_body':'IKA123456'},
                       {'id':'c','sender':self.settings.support_email,'to':'b@example.test','body':'Please check power.','is_support':True}]}
        self.gmail.read_review_thread=MagicMock(return_value=view)
        async def run():
            async with main.generation_slot('followup','t1'):
                scoped=await main.gmail_call('read_review_thread','t1')
                self.assertNotIn('IKA123456',str(scoped))
                self.assertEqual([t['id'] for t in scoped['turns']],['b','c'])
            self.assertEqual(await main.gmail_call('read_review_thread','t1'),view)
        asyncio.run(run())

    def test_ambiguous_remote_error_stays_unknown(self):
        self.assertEqual(self.send_error(error(500,'INTERNAL')),('unknown',200,409))

    def test_repair_success_from_fresh_fetch(self):
        a,u=self.mirror()
        a.repair('broken','recent','ValueError')
        with a.connection() as db:db.execute('UPDATE mail_repair SET next_retry=0')
        u.threads().get.side_effect=None
        u.history().list.return_value.execute.return_value={'historyId':'111'}
        u.threads().get.return_value.execute.return_value=raw('broken','Now readable')
        self.tick()
        self.assertEqual(a.failures(),[])
        self.assertIsNotNone(a.get('broken'))


class Identity(unittest.TestCase):
    for name in ('setUp','ready','tearDown','login','start','add','h'):
        locals()[name]=getattr(mbtest.Mailboxes,name)

    def test_admin_failure_list_excludes_bodies_and_other_roles(self):
        a=mail_sync.store()
        a.repair('thread-sample','recent','ValueError')
        url=mbtest.ROOT+'/stability/status'
        self.assertEqual(self.staff.get(url).status_code,403)
        response=self.admin.get(url)
        self.assertEqual(response.status_code,200,response.text)
        item=response.json()['mailboxes'][0]['failures'][0]
        self.assertEqual(set(item),{'thread_id','stage','attempts','error','next_retry','status'})

    def test_temporary_auth_admin_only_no_stale_recovery(self):
        box=self.add()
        api=self.fake.service.users().getProfile().execute
        api.side_effect=error(401)
        denied=self.admin.get('/review/drafts/r1',headers=self.h())
        self.assertEqual(denied.status_code,503)
        self.assertIn('重新检测',denied.json()['detail'])
        self.assertNotIn('已失效',denied.json()['detail'])
        current=self.admin.get(mbtest.ROOT).json()['mailboxes'][1]
        self.assertEqual(current['auth_state'],'temporary')
        url=mbtest.ROOT+'/'+box['id']+'/recheck'
        payload={'revision':current['revision']}
        self.assertEqual(self.staff.post(url,json=payload).status_code,403)
        api.side_effect=None
        api.return_value={'emailAddress':'different@example.test'}
        self.assertEqual(self.admin.post(url,json=payload).status_code,409)
        api.return_value={'emailAddress':box['email']}
        self.assertEqual(self.admin.post(url,json=payload).status_code,200)
        self.assertEqual(self.admin.post(url,json=payload).status_code,409)
        self.assertEqual(self.admin.get('/review/drafts/r1',headers=self.h()).status_code,409)
        self.remote.send.assert_not_called()


class Runtime(unittest.IsolatedAsyncioTestCase):
    async def test_background_reserves_manual_slot(self):
        pool=stability.Capacity(2)
        async with pool.slot(True):
            async def low():
                async with pool.slot(True):return 1
            queued=asyncio.create_task(low())
            await asyncio.sleep(.01)
            async with pool.slot(False):self.assertFalse(queued.done())
        self.assertEqual(await queued,1)

    async def test_half_open_one_probe_and_local_dedup(self):
        p=SimpleNamespace(provider_name='test-recovery')
        calls=[]
        @stability.guarded
        async def call(provider):
            calls.append(1)
            if len(calls)<4:raise TimeoutError()
            return 'ok'
        for _ in range(3):
            with self.assertRaises(TimeoutError):await call(p)
        with self.assertRaises(RuntimeError):await call(p)
        self.assertEqual(len(calls),3)
        c=stability._circuits[('test-recovery','','')]
        c.until=time.monotonic()-.1
        self.assertEqual(await call(p),'ok')
        self.assertEqual(c.failures,0)
        self.assertEqual(await call(p),'ok')
        with patch.object(stability.log,'warning') as logged:
            stability.alert('test_dedup')
            stability.alert('test_dedup')
            logged.assert_called_once()
