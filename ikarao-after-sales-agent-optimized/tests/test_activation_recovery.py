"""Authorized archived recovery through the real worker and profile endpoints."""
import asyncio
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from app import activation_recovery, company_device_lookup as devices, customer_inquiry, customer_profiles
from app import document_reading, feature_routes, image_evidence, mail_sync, mailboxes, stored_mail
from app.mail_archive import MailArchive
from test_stored_mail import login, message, offline
import test_workbench


CONFIG=dict(environment='production',url=devices.PRODUCTION_URL,mailbox_ids=['default'])
S3='BKS3b26030190024'
X2='BKX2a25100190008'
OLD='BKX1f24100190071'
ACTIVATED_AT='2026-08-17 09:22:45'


class ActivationRecovery(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def recovery_environment(self):
        return patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_ACTIVATION_RECOVERY_ENABLED='true',
                          COMPANY_SN_LOOKUP_CONFIG=json.dumps(CONFIG),
                          COMPANY_SN_PRODUCTION_AUTHORIZATION='isolated-test')

    def worker(self, work,*args):
        with mailboxes.init().connection() as db:
            binding=mailboxes.bind(mailboxes.load(db,'default'))
        token=mailboxes.current.set(binding)
        try:
            return work(*args)
        finally:
            mailboxes.current.reset(token)

    def tick(self,archive):
        self.worker(lambda:asyncio.run(stored_mail.enrich_profile(archive)))

    def case(self,archive,thread,serial='', *, age=0,state='pending',attempt=None,manual=False):
        email=f'{thread}@example.test'
        text='My device needs help.'
        if serial and not manual:
            text+=' Serial Number: '+serial
        turn={**message(thread+'-mail',text,age),'sender':email}
        view={'thread_id':thread,'subject':'Fixture','turns':[turn]}
        summary={'reply_state':state,'customer':email,'latest_customer_message_id':turn['id']}
        if state=='no_reply':
            summary['disposition']={'reason':'isolated fixture'}
        archive.save(view,summary,[email])
        self.worker(stored_mail.prepare_profile,archive,thread)
        if manual:
            profiles=feature_routes.store()
            inquiry=customer_inquiry.read(profiles,thread,email)
            customer_profiles.manual_save(profiles,email,{'serial_number':serial},[],
                profiles.customer(email)['revision'],'Fixture',thread,inquiry_revision=inquiry['revision'])
        if attempt is not None:
            with archive.connection() as db:
                db.execute('''INSERT INTO mail_profile_enrichment(mailbox,thread_id,revision,due,attempt)
                              VALUES (?,?,?,?,?)''',(archive.mailbox,thread,stored_mail.revision(view),
                                                    time.time()+3600,attempt))

    def activation(self,client,thread):
        response=client.get(f'/review/threads/{thread}/customer-profile')
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['activation']

    def test_cohort_owns_the_exact_activation_scope_until_and_after_exhaustion(self):
        profiles=feature_routes.store()
        key='cohort-key'
        with profiles.db() as db:
            db.execute('CREATE TABLE company_activation_cohort_guard (key TEXT PRIMARY KEY,batch TEXT,disposition TEXT)')
            db.execute('INSERT INTO company_activation_cohort_guard VALUES (?,?,?)',(key,'fixture','managed'))
        for recovery in (False,True):
            owner,pending=devices.claim(profiles,key,save_activation=True,recovery=recovery)
            self.assertEqual((owner,pending.get('reason')),('','batch_in_progress'))
        with profiles.db() as db:
            devices.save_activation_snapshot(db,key,'batch',json.dumps(devices.result('not_found')))
            db.execute("UPDATE company_activation_cohort_guard SET disposition='skipped_exhausted' WHERE key=?",(key,))
        owner,miss=devices.claim(profiles,key,save_activation=True,recovery=True)
        self.assertEqual((owner,miss['status']),('','not_found'))
        self.assertTrue(devices.claim(profiles,'new-confirmed-binding',save_activation=True)[0])

    def test_pending_activation_endpoint_prioritizes_visible_inbox_without_outbound_requests(self):
        client=login()
        with tempfile.TemporaryDirectory() as directory, self.recovery_environment(), \
             patch.dict(os.environ,MAIL_ACTIVATION_PENDING_QUEUE=str(Path(directory)/'queue.db')), \
             patch.object(devices,'fetch',side_effect=AssertionError('profile request must not access the provider')):
            queue=Path(directory)/'queue.db'
            with sqlite3.connect(queue) as db:
                db.executescript('''CREATE TABLE meta (key TEXT PRIMARY KEY,value TEXT);
                    CREATE TABLE provider(query_group TEXT PRIMARY KEY,state TEXT DEFAULT 'pending',attempt INTEGER DEFAULT 0,due REAL DEFAULT 0);
                    CREATE TABLE member(key TEXT PRIMARY KEY,mailbox TEXT,thread TEXT,message TEXT,category TEXT,query_group TEXT,status TEXT DEFAULT 'pending');
                    CREATE TABLE activation_open_priority (query_group TEXT PRIMARY KEY,focused_at REAL,expires REAL);''')
            archive=mail_sync.store()
            self.case(archive,'visible-pending',S3)
            self.case(archive,'old-pending',OLD,age=500)
            self.case(archive,'already-replied',X2,state='replied')
            path='/review/threads/visible-pending/activation-status'
            self.assertFalse(client.get(path).json()['waiting'])
            self.assertTrue(client.post(path,json={}).json()['waiting'])
            self.assertTrue(client.get(path).json()['waiting'])
            for thread in ('old-pending','already-replied'):
                self.assertFalse(client.post(f'/review/threads/{thread}/activation-status',json={}).json()['waiting'])
            with sqlite3.connect(queue) as db:
                self.assertEqual(db.execute('SELECT thread FROM member').fetchall(),[('visible-pending',)])
                self.assertEqual(db.execute('SELECT count(*) FROM activation_open_priority').fetchone()[0],1)
            self.case(archive,'visible-pending',S3,state='replied')
            self.assertFalse(client.get(path).json()['waiting'])
            queue.unlink()
            self.case(archive,'next-pending',S3)
            self.assertFalse(client.post('/review/threads/next-pending/activation-status',json={}).json()['waiting'])
            self.assertTrue(client.get('/review/threads/next-pending/customer-profile').json()['activation_queue'])
            self.assertFalse(queue.exists())

    def test_terminal_and_missing_jobs_recover_only_confirmed_sn_and_keep_results(self):
        client=login()
        seen=[]

        def simulate(request):
            serial=json.loads(request.content)['sn']
            seen.append(serial)
            self.assertIn(serial,{S3,X2,OLD})
            rows=[{'sn':serial,'actAt':ACTIVATED_AT}] if serial==S3 else []
            return httpx.Response(200,json={'code':200,'data':{'total':len(rows),'records':rows}})

        transport=httpx.MockTransport(simulate)
        original=devices.fetch
        with ExitStack() as stack:
            stack.enter_context(self.recovery_environment())
            stack.enter_context(patch.object(devices,'fetch',side_effect=lambda cfg,sn:original(cfg,sn,transport=transport)))
            offline(stack)
            mirror=mail_sync.store()
            self.case(mirror,'shell',S3,manual=True,attempt=stored_mail.PROFILE_MAX_ATTEMPTS)
            self.case(mirror,'breaker',X2,age=1,attempt=stored_mail.PROFILE_MAX_ATTEMPTS)
            self.case(mirror,'missed',OLD,age=45)
            self.case(mirror,'unknown')
            self.case(mirror,'answered',S3,state='replied')
            self.case(mirror,'regular',OLD,attempt=1)

            for thread in ('shell','breaker','missed'):
                self.assertEqual(self.activation(client,thread)['reason'],'not_saved')
            self.assertEqual(seen,[])
            with patch.dict(os.environ,MAIL_ACTIVATION_RECOVERY_ENABLED='false'):
                self.tick(mirror)
            disabled=dict(CONFIG,mailbox_ids=['another-mailbox'])
            with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(disabled)):
                self.tick(mirror)
            self.assertEqual(seen,[])

            self.tick(mirror)
            self.assertEqual(seen,[S3])
            self.tick(mirror)
            self.assertEqual(seen,[S3])
            for expected in ([S3,X2],[S3,X2,OLD]):
                with mirror.connection() as db:
                    db.execute('UPDATE mail_history_summary_budget SET next_due=0 WHERE priority=?',
                               (stored_mail.PROFILE_BUDGET,))
                self.tick(MailArchive(mirror.path,mirror.mailbox))
                self.assertEqual(seen,expected)

            profiles=feature_routes.store()
            with profiles.db() as db:
                db.execute('UPDATE company_serial_cache SET until=0')
            devices.claim(profiles,'another-job')
            saved=self.activation(client,'shell')
            self.assertEqual((saved['status'],saved['serial_number'],saved['first_activated_at']),
                             ('found',S3,ACTIVATED_AT))
            for thread in ('breaker','missed'):
                saved=self.activation(client,thread)
                self.assertEqual(saved['status'],'not_found')
                self.assertIsNone(saved['first_activated_at'])
            self.assertEqual(self.activation(client,'unknown')['reason'],'no_confirmed_serial')
            self.assertEqual(self.activation(client,'regular')['reason'],'not_saved')
            with mirror.connection() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM mail_activation_recovery').fetchone()[0],0)
                self.assertEqual(db.execute('SELECT attempt FROM mail_profile_enrichment WHERE thread_id=?',
                                           ('shell',)).fetchone()[0],stored_mail.PROFILE_MAX_ATTEMPTS)
            self.assertEqual(seen,[S3,X2,OLD])

            script="""
import sys
from dataclasses import replace
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import main
from app.config import Settings
main._settings=replace(Settings.from_env(),sqlite_db_path=sys.argv[1],operations_db_path=sys.argv[2],
                       support_email=sys.argv[3],cron_shared_secret=sys.argv[4],worker_enabled=False)
endpoint='/review/threads/shell/customer-profile'
with patch('app.company_device_lookup.fetch',side_effect=AssertionError('unexpected device request')), \
        patch('app.main.gmail_call',side_effect=AssertionError('unexpected Gmail request')):
    client=TestClient(main.app,base_url='http://localhost',headers={'Origin':'http://localhost'})
    response=client.post('/review/connect',json={'username':'readerTest','password':'isolated-password'})
    assert response.status_code==200,response.text
    response=client.get(endpoint)
    assert response.status_code==200,response.text
    assert response.json()['activation']['first_activated_at']==sys.argv[5],response.text
"""
            restart=subprocess.run([sys.executable,'-c',script,self.settings.sqlite_db_path,self.settings.operations_db_path,
                                   self.settings.support_email,self.settings.cron_shared_secret,ACTIVATED_AT],
                                  cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=15)
            self.assertEqual(restart.returncode,0,restart.stderr)

    def test_legacy_cached_result_can_be_preserved_without_an_external_request(self):
        profiles=feature_routes.store()
        key='legacy-verified-activation'
        devices.claim(profiles,key)
        found=devices.result('found',first_activated_at=ACTIVATED_AT)
        with profiles.db() as db:
            db.execute("UPDATE company_serial_cache SET token='',until=0,payload=? WHERE key=?",(json.dumps(found),key))
        self.assertEqual(devices.claim(profiles,key,save_activation=True,recovery=True),('',found))
        with profiles.db() as db:
            db.execute('DELETE FROM company_serial_cache')
        self.assertEqual(devices.claim(profiles,key,save_activation=True,recovery=True),('',found))

    def test_rate_limit_defers_other_recovery_and_removed_threads_never_query(self):
        client=login()
        with self.recovery_environment(), patch.object(devices,'fetch',return_value=devices.result('error','rate_limited')) as fetch:
            mirror=mail_sync.store()
            self.case(mirror,'shell',S3)
            self.case(mirror,'breaker',X2,age=1)
            self.tick(mirror)
            fetch.assert_called_once_with(CONFIG,S3)
            with mirror.connection() as db:
                db.execute('UPDATE mail_history_summary_budget SET next_due=0 WHERE priority=?',
                           (stored_mail.PROFILE_BUDGET,))
                cooldown=db.execute('SELECT next_due FROM mail_history_summary_budget WHERE priority=?',
                                    (activation_recovery.COOLDOWN_PRIORITY,)).fetchone()[0]
                self.assertGreater(cooldown,time.time()+activation_recovery.RATE_LIMIT_WAIT-10)
            self.tick(mirror)
            fetch.assert_called_once()
            self.assertEqual(self.activation(client,'breaker')['reason'],'not_saved')
            mirror.remove('breaker')
            with mirror.connection() as db:
                self.assertFalse(db.execute('SELECT 1 FROM mail_activation_recovery WHERE thread_id=?',
                                            ('breaker',)).fetchone())

    def test_stale_result_is_discarded_when_pending_state_changes_during_lookup(self):
        login()
        with self.recovery_environment():
            mirror=mail_sync.store()
            self.case(mirror,'shell',S3)

            def finish_after_reply(config,serial):
                self.assertEqual(serial,S3)
                with mirror.connection() as db:
                    db.execute("UPDATE mail_threads SET state='replied' WHERE mailbox=? AND id='shell'",(mirror.mailbox,))
                return devices.result('found',first_activated_at=ACTIVATED_AT)

            with patch.object(devices,'fetch',side_effect=finish_after_reply) as fetch:
                self.tick(mirror)
                fetch.assert_called_once()
            with feature_routes.store().db() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='company_activation_snapshot'").fetchone())
                self.assertEqual(db.execute('SELECT COUNT(*) FROM company_serial_cache').fetchone()[0],0)

    def test_miss_is_rechecked_and_later_activation_is_kept_without_hiding_a_temporary_failure(self):
        client=login()
        with self.recovery_environment(), patch.object(devices,'fetch') as fetch:
            mirror=mail_sync.store()
            self.case(mirror,'breaker',X2)
            fetch.return_value=devices.result('not_found')
            self.tick(mirror)
            self.assertEqual(self.activation(client,'breaker')['status'],'not_found')

            def next_check(*,age_out=False):
                with mirror.connection() as db:
                    db.execute('DELETE FROM mail_history_summary_budget')
                    if age_out:
                        db.execute('UPDATE mail_activation_scan_v2 SET latest_ms=?,thread_id=?,resume_at=0',
                                   activation_recovery.START)
                with feature_routes.store().db() as db:
                    db.execute('DELETE FROM company_serial_cache')
                    if age_out:
                        db.execute('UPDATE company_activation_attempt SET checked_at=1')
                self.tick(MailArchive(mirror.path,mirror.mailbox))

            next_check()
            fetch.assert_called_once()
            fetch.return_value=devices.result('error','timeout')
            next_check(age_out=True)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(self.activation(client,'breaker')['status'],'not_found')
            with feature_routes.store().db() as db:
                saved=json.loads(db.execute('SELECT payload FROM company_activation_snapshot').fetchone()[0])
                attempt=json.loads(db.execute('SELECT error FROM company_activation_attempt').fetchone()[0])
                self.assertEqual((saved['status'],attempt['reason']),('not_found','timeout'))

            with mirror.connection() as db:
                db.execute('UPDATE mail_activation_recovery SET due=0')
            fetch.return_value=devices.result('found',first_activated_at=ACTIVATED_AT)
            next_check()
            self.assertEqual(fetch.call_count,3)
            self.assertEqual(self.activation(client,'breaker')['first_activated_at'],ACTIVATED_AT)
            next_check(age_out=True)
            self.assertEqual(fetch.call_count,3)

    def test_preview_is_read_only_and_optional_history_can_rebuild_missing_inquiry(self):
        client=login()
        with self.recovery_environment(), patch.object(devices,'fetch',
                return_value=devices.result('found',first_activated_at=ACTIVATED_AT)) as fetch:
            mirror=mail_sync.store()
            self.case(mirror,'history',S3,age=14,state='replied',attempt=1)
            profiles=feature_routes.store()
            email='history@example.test'
            self.assertFalse(customer_inquiry.read(profiles,'history',email).get('latest_message_id'))
            read_only=MailArchive(mirror.path,mirror.mailbox,read_only=True)

            @contextmanager
            def readonly_profiles():
                with sqlite3.connect(Path(profiles.path).as_uri()+'?mode=ro',uri=True) as connection:
                    connection.row_factory=sqlite3.Row
                    yield connection

            with patch.object(profiles,'db',readonly_profiles), patch.object(mail_sync,'store',return_value=read_only):
                plan=self.worker(lambda:activation_recovery.preview(read_only,profiles,state='replied'))
            self.assertEqual(plan,{'evaluated':1,'authorized':True,'complete':True,'counts':{'changed':1}})
            self.assertFalse(customer_inquiry.read(profiles,'history',email).get('latest_message_id'))
            self.tick(mirror)
            fetch.assert_not_called()
            with patch.dict(os.environ,MAIL_ACTIVATION_RECOVERY_HISTORY_DAYS='30'):
                self.tick(mirror)
            fetch.assert_called_once_with(CONFIG,S3)
            self.assertEqual(self.activation(client,'history')['first_activated_at'],ACTIVATED_AT)
            self.assertFalse(profiles.customer(email)['fields'].get('serial_number'))
            self.case(mirror,'older-closed',OLD,age=120,state='no_reply')
            with mirror.connection() as db:
                db.execute('DELETE FROM mail_history_summary_budget')
            with patch.dict(os.environ,MAIL_ACTIVATION_RECOVERY_HISTORY_DAYS='all'):
                self.tick(mirror)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(self.activation(client,'older-closed')['first_activated_at'],ACTIVATED_AT)

    def test_denied_access_waits_before_new_authorization_check(self):
        denied=devices.result('error','permission_denied')
        now=1800000000
        self.assertFalse(devices.activation_recheck_due(denied,now,None,now+1,True))
        self.assertTrue(devices.activation_recheck_due(
            denied,now,None,now+devices.DENIED_RECHECK_SECONDS,True))

    def test_late_local_photo_queues_activation_without_opening_mail_or_enabling_bulk_scan(self):
        client=login()
        with (self.recovery_environment(), patch.dict(os.environ,MAIL_ACTIVATION_RECOVERY_ENABLED='false'),
              patch.object(devices,'fetch',return_value=devices.result('found',first_activated_at=ACTIVATED_AT)) as fetch):
            mirror=mail_sync.store()
            thread,mid,email='photo','image-mail','photo@example.test'
            file={'filename':'label.png','mime_type':'image/png'}
            turn={**message(mid,'Break X2 label attached.'),'sender':email,'attachments':[file]}
            view={'thread_id':thread,'subject':'Fixture','turns':[turn]}
            mirror.save(view,{'reply_state':'pending','customer':email,'latest_customer_message_id':mid},[email])
            self.worker(stored_mail.prepare_profile,mirror,thread)
            reading=image_evidence.local(dict(file,kind='image',message_id=mid,index=0,status='read',engine='ocr',
                                               confidence=.99,text='Serial Number: '+X2,
                                               image_engine=document_reading.IMAGE_ENGINE))
            mirror.save_message_reading(thread,document_reading.ENGINE,reading)
            self.worker(devices.after_reading,view)
            fetch.assert_not_called()
            self.tick(mirror)
            fetch.assert_called_once_with(CONFIG,X2)
            self.assertEqual(self.activation(client,thread)['first_activated_at'],ACTIVATED_AT)
