"""Offline mailbox boundary tests. No real credentials or Gmail network transport."""
import asyncio
import base64
import os
import secrets
import time
import unittest
import uuid
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit, parse_qs

from fastapi.testclient import TestClient
import test_api
import test_workbench
from app import main, mailboxes as mb, review_routes as review
from app.gmail_client import GmailServiceClient

ROOT='/review/mailboxes'
ORIGIN='http://localhost'
SECOND='second@example.test'
REAL_EXCHANGE=mb.exchange


class Mailboxes(unittest.TestCase):
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown

    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        os.environ.update(MAILBOX_OAUTH_CLIENT_ID='synthetic-web-client',
                          MAILBOX_OAUTH_CLIENT_SECRET='synthetic-web-secret',
                          MAILBOX_TOKEN_KEY=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
                          MAILBOX_OAUTH_REDIRECT_URI=ORIGIN+mb.CALLBACK)
        users=review.users()
        users.setup(users.grant_setup(),'adminQA','Admin QA','testing')
        users.add(users.users()[0],'userQA','Staff QA','testing','staff')
        self.uid=users.users()[1]['id']
        self.admin=self.login('adminQA')
        self.staff=self.login('userQA')
        self.fake=object.__new__(GmailServiceClient)
        self.fake.support_email=SECOND
        self.fake.service=MagicMock()
        u=self.fake.service.users()
        u.getProfile().execute.return_value={'emailAddress':SECOND}
        u.threads().get().execute.return_value={'messages':[]}
        d=self.remote=u.drafts()
        self.raw={}
        def write(**kw):
            self.raw={'id':'r1','message':{'threadId':'t1','id':'msg',**kw['body']['message']}}
            return MagicMock(execute=lambda:self.raw)
        d.create.side_effect=write
        d.update.side_effect=write
        d.get.return_value.execute.side_effect=lambda:self.raw
        d.send.return_value.execute.return_value={'id':'fake-sent','threadId':'t1'}
        p=patch.object(main,'build_gmail',return_value=self.fake)
        self.builder=p.start()
        self.addCleanup(p.stop)
        p=patch.object(mb,'exchange',new=AsyncMock(return_value=(SECOND,'mock-refresh-not-a-real-grant')))
        self.exchange=p.start()
        self.addCleanup(p.stop)

    def test_phone_status_is_read_only_and_independent_of_selected_mailbox(self):
        with patch.object(mb,'select',side_effect=AssertionError('unexpected mailbox selection')):
            for actor in (self.staff,self.admin):
                response=actor.get('/review/phone-sync')
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json(),dict(configured=False,status='unconfigured',last_sync=None))
            self.assertIn(self.client.get('/review/phone-sync').status_code,(401,403))
        self.assertEqual(self.staff.post('/review/phone-sync',json={'mode':'incremental'}).status_code,403)

    def login(self,username):
        c=TestClient(main.app,base_url=ORIGIN,headers={'origin':ORIGIN})
        self.assertEqual(c.post('/review/connect',json=dict(username=username,password='testing')).status_code,200)
        return c

    def start(self,**fields):
        r=self.admin.post(ROOT+'/oauth/start',json=fields)
        self.assertEqual(r.status_code,200,r.text)
        q=parse_qs(urlsplit(r.json()['authorization_url']).query)
        self.assertEqual(q['client_id'],[os.environ['MAILBOX_OAUTH_CLIENT_ID']])
        self.assertNotIn('client_secret',q)
        self.assertNotIn(os.environ['MAILBOX_OAUTH_CLIENT_SECRET'],r.text)
        self.assertEqual(q['code_challenge_method'],['S256'])
        self.assertNotIn('gmail.send',q['scope'][0])
        return dict(code='synthetic',state=q['state'][0])

    def add(self):
        r=self.admin.post(mb.CALLBACK,json=self.start())
        self.assertEqual(r.status_code,200,r.text)
        rows=self.admin.get(ROOT).json()['mailboxes']
        self.first,self.second=rows
        self.assertFalse(self.second['auto_draft'])
        self.assertNotIn('mock-refresh',str(rows))
        return self.second

    def h(self,box=None):
        b=box or self.second
        return {'X-Mailbox-Id':b['id'],'X-Mailbox-Revision':str(b['revision'])}

    def change(self,**fields):
        r=self.admin.put(ROOT+'/'+self.second['id'],json=dict(revision=self.second['revision'],**fields))
        self.assertEqual(r.status_code,200,r.text)
        self.second=r.json()['mailbox']

    def test_oauth_single_use_session_expiry_encryption_and_reauth_identity(self):
        self.assertEqual(self.staff.post(ROOT+'/oauth/start',json={}).status_code,403)
        token=self.start()
        other=self.login('adminQA')
        self.assertEqual(other.post(mb.CALLBACK,json=token).status_code,409)
        with mb.init().connection() as db:
            db.execute('UPDATE mailbox_states SET expires=0')
        self.assertEqual(self.admin.post(mb.CALLBACK,json=token).status_code,409)
        self.exchange.assert_not_called()
        box=self.add()
        with mb.init().connection() as db:
            self.assertNotIn(b'mock-refresh',db.execute('SELECT grant_enc FROM mailboxes WHERE id=?',(box['id'],)).fetchone()[0])
        token=self.start(mailbox_id=box['id'],revision=box['revision'])
        self.exchange.return_value=('another@example.test','bad-identity')
        for _ in range(2):
            self.assertEqual(self.admin.post(mb.CALLBACK,json=token).status_code,409)
        self.assertEqual(self.exchange.await_count,2)
        self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1],box)
        self.exchange.return_value=(SECOND,'rotated-for-test')
        self.assertEqual(self.admin.post(mb.CALLBACK,json=self.start(mailbox_id=box['id'],revision=box['revision'])).status_code,200)
        self.assertEqual(self.admin.get('/review/settings',headers=self.h()).status_code,409)
        del os.environ['MAILBOX_TOKEN_KEY']
        self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1]['status'],'reauth_required')
        self.assertEqual(self.admin.post(ROOT+'/oauth/start',json={}).status_code,503)

    def test_omitted_scope_permission_revocation_and_download(self):
        self.add()
        self.assertEqual(self.staff.get('/review/drafts').status_code,409)
        self.assertEqual(self.staff.get('/review/status').json()['mailbox'],None)
        self.assertEqual(self.staff.get('/review/drafts',headers=self.h()).status_code,403)
        self.assertEqual(self.staff.put(ROOT+'/'+self.second['id'],json={'revision':1,'enabled':False}).status_code,403)
        self.change(member_ids=[self.uid])
        self.assertEqual(len(self.staff.get(ROOT).json()['mailboxes']),2)
        self.assertEqual(self.staff.get('/review/settings?mailbox_id='+self.second['id']).status_code,200)
        self.assertEqual(self.staff.get('/review/settings?mailbox_id=default',headers=self.h()).status_code,400)
        previous=self.h()
        self.change(member_ids=[])
        self.assertEqual(self.staff.get('/review/settings',headers=previous).status_code,403)
        self.assertEqual(self.staff.get('/review/settings?mailbox_id='+self.second['id']).status_code,403)
        self.assertEqual(self.staff.get('/review/settings',headers=self.h(self.first)).status_code,200)
        self.change(enabled=False)
        self.assertEqual(self.admin.get('/review/settings',headers=self.h()).status_code,409)
        self.gmail.read_review_draft.assert_not_called()

    def test_sender_signature_attachments_and_preview_version(self):
        self.add()
        self.change(sender_name='第二组',default_signature='Second team',member_ids=[self.uid])
        h=self.h()
        payload=dict(confirmed=True,request_id=str(uuid.uuid4()),to='a@example.test',subject='Synthetic',
                     body='A synthetic message.',signature_revision=0)
        path='/review/compose/drafts'
        self.assertEqual(self.staff.post(path,json={**payload,'from_address':'spoof@example.test'},headers=h).status_code,422)
        r=self.staff.post(path,json=payload,headers=h)
        self.assertEqual(r.status_code,200,r.text)
        d=r.json()['draft']
        self.assertEqual(d['editor_body'],payload['body'])
        mime=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.raw['message']['raw']))
        self.assertEqual(str(mime['From']),'第二组 <'+SECOND+'>')
        self.assertEqual(mime.get_content(),payload['body']+'\n\nSecond team')
        route='/review/drafts/r1'
        upload=self.staff.post(route+'/uploads?filename=example.txt',content=b'example',headers=h).json()['id']
        self.assertEqual(self.staff.get('/review/uploads/'+upload,headers=self.h(self.first)).status_code,404)
        data=dict(body='Confirmed by a fake reviewer.',revision=d['revision'],thread_revision=d['thread_revision'],
                  signature_revision=0,upload_ids=[upload])
        r=self.staff.post(route+'/prepare-send',headers=h,json=data)
        self.assertEqual(r.status_code,200,r.text)
        confirm=dict(confirmed=True,token=r.json()['token'])
        self.assertNotEqual(self.staff.post(route+'/send',headers=self.h(self.first),json=confirm).status_code,200)
        self.change(default_signature='Changed')
        self.assertEqual(self.staff.post(route+'/send',headers=self.h(),json=confirm).status_code,409)
        self.remote.send.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()
        r=self.staff.put('/review/settings',headers=self.h(self.first),json=dict(revision=0,scope='personal',section='signature',signature=''))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.staff.get('/review/settings',headers=self.h()).json()['personal']['signature'],'')
        data.update(signature_revision=1)
        r=self.staff.post(route+'/prepare-send',headers=self.h(),json=data)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['draft']['reply_body'],data['body'])
        r=self.staff.post(route+'/send',headers=self.h(),json=dict(confirmed=True,token=r.json()['token']))
        self.assertEqual(r.status_code,200,r.text)
        self.remote.send.assert_called_once()

    def test_background_and_history_isolated(self):
        self.add()
        self.change(reply_language='nl',auto_draft=True)
        self.assertFalse(main.get_operations().auto_scan(self.settings.support_email)['enabled'])
        seen=[]
        async def tick():
            s=main.get_settings()
            seen.append(s.support_email)
            review.archive().save_thread(dict(test_workbench.view(),subject=s.support_email))
            review.archive().event('t1','r1','generated',{})
            self.assertEqual(review.archive().get_thread('t1')['subject'],s.support_email)
            if s.support_email==SECOND:
                self.assertEqual(main.get_operations().auto_scan(SECOND)['reply_language'],'nl')
                self.assertIsNot(main.get_state_store(),self.processed)
                self.assertEqual((await main.verify_mailbox())['emailAddress'],SECOND)
        asyncio.run(mb.each(tick))
        self.assertEqual(seen,[self.settings.support_email,SECOND])
        self.assertEqual(review.archive().get_thread('t1')['subject'],self.settings.support_email)
        self.change(enabled=False)
        seen.clear()
        asyncio.run(mb.each(tick))
        self.assertEqual(seen,[self.settings.support_email])

    def test_wrong_google_profile_invalidates_only_one(self):
        self.add()
        self.fake.service.users().getProfile().execute.return_value={'emailAddress':'wrong@example.test'}
        r=self.admin.get('/review/drafts/r1',headers=self.h())
        self.assertNotEqual(r.status_code,200)
        self.remote.get.assert_not_called()
        self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1]['status'],'reauth_required')
        self.assertEqual(self.admin.get('/review/drafts/r1',headers=self.h(self.first)).status_code,200)

    def test_atomic_settings_failure_concurrent_save_and_recovery(self):
        from concurrent.futures import ThreadPoolExecutor
        b=self.add()
        changes={'auto_draft':True,'reply_language':'nl','sender_name':'Test'}
        for method in ('save','write_timer'):
            with patch.object(mb,method,side_effect=RuntimeError('offline write failure')):
                with self.assertRaises(RuntimeError):
                    self.change(**changes)
            self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1],b)
        def edit(lang):
            return self.admin.put(ROOT+'/'+b['id'],json=dict(changes,revision=b['revision'],reply_language=lang)).status_code
        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(sorted(workers.map(edit,['nl','de'])),[200,409])
        saved=self.admin.get(ROOT).json()['mailboxes'][1]
        self.assertTrue(saved['auto_draft'])
        self.assertEqual(saved['revision'],b['revision']+1)
        box=mb.all_boxes()[1]
        ops=mb.operations(box)
        original=ops.auto_scan(SECOND)
        ops._atomic('auto-scan:'+SECOND,lambda state:({**state,'enabled':False,'timer_commit':'torn'},None))
        self.assertEqual(mb.recover_timer(box),original)
        self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1],saved)
        self.assertEqual(self.admin.put(ROOT+'/'+b['id'],json=dict(revision=1,enabled=False)).status_code,409)
        self.assertEqual(ops.auto_scan(SECOND),original)

    def test_web_missing_or_desktop_reused_disables_only_new_authorization(self):
        original=main.base_settings()
        for overrides in ({'MAILBOX_OAUTH_CLIENT_ID':''},{'MAILBOX_OAUTH_CLIENT_SECRET':''},
                          {'MAILBOX_OAUTH_CLIENT_ID':original.gmail_client_id}):
            with self.subTest(config=tuple(overrides)),patch.dict(os.environ,overrides):
                state=self.admin.get(ROOT).json()
                self.assertFalse(state['oauth_configured'])
                self.assertTrue(state['mailboxes'][0]['available'])
                self.assertIs(mb.bind(mb.all_boxes()[0]).settings,original)
                self.assertEqual(self.admin.post(ROOT+'/oauth/start',json={}).status_code,503)
                self.assertEqual(self.admin.get('/review/drafts/r1').status_code,200)
        self.exchange.assert_not_called()
        self.builder.assert_not_called()

    def test_legacy_ciphertext_and_web_grants_never_mix_clients(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.add()
        original=main.base_settings()
        default,second=mb.all_boxes()
        self.assertIs(mb.bind(default).settings,original)
        second_settings=mb.bind(second).settings
        self.assertEqual(second_settings.gmail_client_id,'synthetic-web-client')
        self.assertEqual(second_settings.gmail_client_secret,'synthetic-web-secret')
        self.assertEqual(second_settings.gmail_refresh_token,'mock-refresh-not-a-real-grant')
        # Reproduce 1.7.11 storage without mutating the live row.
        nonce=secrets.token_bytes(12)
        aad=(second['id']+'\0'+second['email']).encode()
        old=dict(second,grant_enc=nonce+AESGCM(mb.key_bytes()).encrypt(nonce,b'old-grant',aad))
        with patch.dict(os.environ,MAILBOX_OAUTH_CLIENT_ID=''):
            legacy=mb.bind(old).settings
            self.assertEqual((legacy.gmail_client_id,legacy.gmail_client_secret,legacy.gmail_refresh_token),
                             (original.gmail_client_id,original.gmail_client_secret,'old-grant'))
            self.assertEqual(self.admin.get('/review/drafts/r1',headers=self.h()).status_code,503)
        for changed in ('different-web-client',original.gmail_client_id):
            with patch.dict(os.environ,MAILBOX_OAUTH_CLIENT_ID=changed):
                self.assertEqual(self.admin.get(ROOT).json()['mailboxes'][1]['status'],'reauth_required')
                self.assertEqual(self.admin.get('/review/drafts/r1',headers=self.h()).status_code,503)
        self.builder.assert_not_called()
        self.gmail.read_review_draft.assert_not_called()
        # A secret may rotate within the same Google project/client.
        for value in ('rotated-a','rotated-b'):
            with patch.dict(os.environ,MAILBOX_OAUTH_CLIENT_SECRET=value):
                bound=mb.current.set(mb.bind(second))
                try:
                    main.get_gmail_client()
                    self.assertEqual(self.builder.call_args.args[0].gmail_client_secret,value)
                finally:
                    mb.current.reset(bound)
        self.assertEqual(self.builder.call_count,2)

    def test_web_client_changed_during_consent_rejected_before_exchange(self):
        auth=self.start()
        with patch.dict(os.environ,MAILBOX_OAUTH_CLIENT_ID='other-client'):
            self.assertEqual(self.admin.post(mb.CALLBACK,json=auth).status_code,409)
        self.exchange.assert_not_called()
        self.assertEqual(len(mb.all_boxes()),1)

    def test_desktop_reauthorization_refresh_validation_and_rollback(self):
        from types import SimpleNamespace
        old=main.base_settings()
        def response(**data):
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:data)
        def authorize(fail):
            state=self.start(mailbox_id='default',revision=0)
            client=MagicMock()
            client.post=AsyncMock(side_effect=[response(refresh_token='new-grant',access_token='short-lived',
                scope=' '.join(mb.DRAFT_ONLY_SCOPES)),ValueError('refresh rejected') if fail else response(access_token='validated')])
            client.get=AsyncMock(return_value=response(emailAddress=old.support_email))
            with patch.object(mb,'exchange',REAL_EXCHANGE),patch('app.mailboxes.httpx.AsyncClient') as transport:
                transport.return_value.__aenter__.return_value=client
                result=self.admin.post(mb.CALLBACK,json=state)
            requests=[call.kwargs['data'] for call in client.post.await_args_list]
            self.assertEqual([row['grant_type'] for row in requests],['authorization_code','refresh_token'])
            for row in requests:
                self.assertEqual(row['client_id'],'synthetic-web-client')
                self.assertEqual(row['client_secret'],'synthetic-web-secret')
            if fail:
                client.get.assert_not_called()
            else:
                self.assertEqual(client.get.await_args.kwargs['headers']['Authorization'],'Bearer validated')
            self.assertNotIn('new-grant',result.text)
            return result.status_code
        self.assertEqual(authorize(True),502)
        self.assertIs(mb.bind(mb.all_boxes()[0]).settings,old)
        self.assertEqual(authorize(False),200)
        new=mb.all_boxes()[0]
        self.assertEqual(mb.bind(new).settings.gmail_client_id,'synthetic-web-client')
        self.assertEqual(mb.bind(new).settings.gmail_refresh_token,'new-grant')
        self.assertEqual(main.base_settings(),old)
        state=self.start(mailbox_id='default',revision=new['revision'])
        self.exchange.return_value=('other@example.test','must-not-replace')
        self.assertEqual(self.admin.post(mb.CALLBACK,json=state).status_code,409)
        self.assertEqual(mb.all_boxes()[0],new)
        with patch.dict(os.environ,MAILBOX_OAUTH_CLIENT_SECRET=''):
            self.assertEqual(self.admin.get('/review/drafts/r1',headers=self.h(new)).status_code,503)
            self.gmail.read_review_draft.assert_not_called()


class HistoryTextAccess(unittest.TestCase):
    setUp=Mailboxes.setUp
    tearDown=Mailboxes.tearDown
    ready=Mailboxes.ready
    login=Mailboxes.login
    start=Mailboxes.start
    add=Mailboxes.add
    h=Mailboxes.h
    change=Mailboxes.change

    def test_local_source_and_revoked_grant(self):
        from app import mail_sync
        from app.mail_archive import MailArchive
        from pathlib import Path
        import tempfile,zlib,json
        self.add()
        with tempfile.TemporaryDirectory() as tmp:
            archive=MailArchive(Path(tmp)/'history.db',self.second['email'])
            view={'thread_id':'case','turns':[{'id':'m','body':'Test searchable note','received_ms':1}]}
            raw=b'{"messages":[{ "id":"m" }]}'
            with archive.connection() as db:
                db.execute('INSERT INTO mail_threads VALUES (?,?,?,?,?,?,?,?,?,?)',(archive.mailbox,'case','sub','','replied',1,0,'{}',zlib.compress(json.dumps(view).encode()),0))
                db.execute('INSERT INTO mail_raw VALUES (?,?,?)',(archive.mailbox,'case',zlib.compress(raw)))
            with patch('app.history_tiers.local_archive',return_value=archive):
                search=self.admin.get('/review/history-text/search?q=SEARCHABLE',headers=self.h())
                self.assertEqual(search.json()['results'][0]['message'],'m')
                doc=self.admin.get('/review/history-text/original?thread=case&summarize=true',headers=self.h())
                self.assertEqual(doc.json()['view'],view);self.assertTrue(doc.json()['history']['items'])
                self.assertEqual(self.admin.get('/review/history-text/source?thread=case',headers=self.h()).content,raw)
                old=self.h();self.change(enabled=False)
                for suffix in ('search?q=note','original?thread=case','source?thread=case'):
                    response=self.admin.get('/review/history-text/'+suffix,headers=old)
                    self.assertIn(response.status_code,(403,409,503))
                    self.assertNotIn('searchable',response.text)
